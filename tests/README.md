# Проверка конвертеров

Выполните из корня проекта на сервере с Docker.

```sh
docker build -t anyconverter:local .
docker run --rm --network none --memory 512m anyconverter:local python -m unittest discover -s tests -v
```

Тесты создают примеры файлов и имитируют ответы Telegram. Токен бота не требуется.
