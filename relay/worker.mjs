// Only Telegram update JSON is forwarded. The bot token and media stay off the Worker.
const header = "X-Telegram-Bot-Api-Secret-Token";

function authorized(request, secret) {
  const supplied = request.headers.get(header);
  if (!secret || secret.length < 32 || supplied?.length !== secret.length) return false;
  let mismatch = 0;
  for (let i = 0; i < secret.length; i++) {
    mismatch |= supplied.charCodeAt(i) ^ secret.charCodeAt(i);
  }
  return mismatch === 0;
}

async function deliver(update, env, timeout) {
  try {
    const response = await fetch(env.ORIGIN + "/telegram", {
      method: "POST",
      // Workers accepts manual redirects. Never forward the secret to a new host.
      redirect: "manual",
      headers: { "Content-Type": "application/json", [header]: env.WEBHOOK_SECRET },
      body: JSON.stringify(update),
      signal: AbortSignal.timeout(timeout),
    });
    if (!response.ok) return false;
    // An HTTP 200 alone might be a hosting provider's wake-up screen.
    const receipt = await response.json();
    return receipt.ok === true && receipt.update_id === update.update_id;
  } catch {
    return false;
  }
}

export default {
  async fetch(request, env) {
    if (request.method !== "POST" || new URL(request.url).pathname !== "/telegram") {
      return new Response("Not found", {status:404});
    }
    if (!authorized(request, env.WEBHOOK_SECRET)) {
      return new Response("Forbidden", {status:403});
    }
    const update = await request.json().catch(() => null);
    if (!Number.isSafeInteger(update?.update_id)) return new Response("Bad update", {status:400});
    const chat = update.message?.chat ?? update.callback_query?.message?.chat;
    if (chat?.type !== "private") return new Response("OK");
    if (await deliver(update, env, 3500)) return new Response("OK");
    try {
      await env.INBOX.send(update);
    } catch {
      // Leave Telegram responsible for redelivery if storage is unavailable.
      return new Response("Retry later", {status:503});
    }
    return Response.json({
      method:"sendMessage",
      chat_id:chat.id,
      text:"Запрос в очереди. Жду ответа сервера. Повторно отправлять файл пока не нужно.",
    });
  },

  async queue(batch, env) {
    for (const message of batch.messages) {
      // A normal GET can start a sleeping instance even when webhook POSTs time out.
      try {
        const check = await fetch(env.ORIGIN + "/", {
          redirect:"manual", signal:AbortSignal.timeout(75000),
        });
        await check.body?.cancel();
      } catch {
        // Still try the actual update if the health check was inconclusive.
      }
      if (await deliver(message.body, env, 15000)) message.ack();
      else message.retry({delaySeconds:Math.min(90, 5 * 2 ** (message.attempts - 1))});
    }
  },
};
