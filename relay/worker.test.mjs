import test from "node:test";
import assert from "node:assert/strict";
import worker from "./worker.mjs";

const update = {update_id:123, message:{chat:{type:"private",id:22}}};
const secret = "z".repeat(42);
const env = {WEBHOOK_SECRET:secret, ORIGIN:"https://example.invalid"};
const request = (key=secret) => new Request("https://relay.invalid/telegram", {
  method:"POST", headers:{"X-Telegram-Bot-Api-Secret-Token":key}, body:JSON.stringify(update),
});

test("untrusted request never reaches Render", async t => {
  const send = t.mock.method(globalThis, "fetch", () => {throw Error();});
  assert.equal((await worker.fetch(request("x".repeat(42)),env)).status,403);
  assert.equal(send.mock.callCount(),0);
});

test("healthy origin needs no queue", async t => {
  t.mock.method(globalThis, "fetch", () => Response.json({ok:true,update_id:123}));
  assert.equal((await worker.fetch(request(),env)).status,200);
});

test("redirects stay on the configured origin and never count as receipts", async t => {
  const calls = [];
  t.mock.method(globalThis, "fetch", (url, options) => {
    calls.push([url, options.redirect]);
    return Response.redirect("https://elsewhere.invalid/", 307);
  });
  const send = t.mock.fn();
  await worker.fetch(request(), {...env, INBOX:{send}});
  assert.equal(send.mock.callCount(), 1);
  const message = {body:update, attempts:1, ack:t.mock.fn(), retry:t.mock.fn()};
  await worker.queue({messages:[message]},env);
  assert.equal(message.retry.mock.callCount(), 1);
  assert.equal(message.ack.mock.callCount(), 0);
  assert.deepEqual(calls, [
    [env.ORIGIN+"/telegram", "manual"],
    [env.ORIGIN+"/", "manual"],
    [env.ORIGIN+"/telegram", "manual"],
  ]);
});

test("HTML, network error or wrong receipt cause durable enqueue before reply", async t => {
  const results = [new Response("<html>Loading</html>"),Response.json({ok:true,update_id:124})];
  t.mock.method(globalThis, "fetch", () => {if (!results.length) throw Error(); return results.shift()});
  const stored = [];
  for(let i=0;i<3;i++) {
    const reply = await worker.fetch(request(), {...env, INBOX:{send:async item=>stored.push(item)}});
    assert.deepEqual(stored[i], update);
    assert.equal((await reply.json()).method,"sendMessage");
  }
  assert.equal((await worker.fetch(request(),env)).status,503);
});

test("worker wakes server and retries until matching receipt", async t => {
  const urls = [];
  t.mock.method(globalThis,"fetch",url=>{
    urls.push(url);
    return Response.json({ok:true,update_id:urls.length===4?123:999});
  });
  const msg={body:update,attempts:1,ack:t.mock.fn(),retry:t.mock.fn()};
  await worker.queue({messages:[msg]},env);
  assert.equal(msg.retry.mock.callCount(),1);
  assert.equal(msg.ack.mock.callCount(),0);
  await worker.queue({messages:[msg]},env);
  assert.equal(msg.ack.mock.callCount(),1);
  assert.deepEqual(urls,[env.ORIGIN+"/",env.ORIGIN+"/telegram",env.ORIGIN+"/",env.ORIGIN+"/telegram"]);
});
