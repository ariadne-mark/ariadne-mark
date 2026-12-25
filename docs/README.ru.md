# Ariadne Mark

**Open-source labeling/provenance toolkit for AI-generated images and video.**

Статус: публичная beta SDK 0.7.3b2. CPU-маркировка изображений через TrustMark и MP4 через TrustMark Q: режим `economy_2s_8f` (8 кадров каждые 2 с) по умолчанию в исследовательской ветке, Economy 5s, Economy 2s и Resilient в одной сборке. Выбор: `SDK(video_profile="economy_2s")`, параметр `sdk.mark(..., video_profile="resilient")`, CLI `--video-profile` или поле `sdk.video_profile` в конфиге продукта. Сохраняются чтение прежних форматов, C2PA-подписание, локальный реестр и self-hosted verifier. Границы поддержки и оставшиеся юридические/эксплуатационные задачи указаны в документации. Аккаунт и API-ключ для локальной работы не нужны. См. [установку](../README.md#quick-start-with-docker) и [режимы видео](implementation/video-profiles.md).

В реестр C2PA включены два продукта Griffonix Inc. — [Ariadne Mark Exporter](https://spec.c2pa.org/conformance-explorer/?recordId=01a21232-8d40-724e-8971-864afc53fc42) как Generator Product с отметкой Max Assurance Level 1 и [Ariadne Mark Verifier](https://spec.c2pa.org/conformance-explorer/?recordId=01a21221-25a1-708e-a58e-843b88b5a4d0) как Validator Product. Эти статусы не распространяются автоматически на SDK и самостоятельные установки.

## Документация для внедрения

[Единая навигация](index.md) связывает quickstart, API/CLI, production-настройку,
режимы и протоколы испытаний. Публичные материалы подготовлены на английском.
Нормативные страницы: [ЕС](compliance/eu-ai-act.md), [Калифорния](compliance/california.md),
[матрица](compliance/requirements-matrix.md), [выдержки](compliance/source-excerpts.md).
Результаты предыдущей сборки: [0.7.3a4](validation/0.7.3a4-results.md).

## Требования → код → тесты

Главная точка входа — [матрица покрытия](../compliance/COVERAGE.md): 15 требований, место реализации, тесты, документация и статус каждого пункта.

- [Машиночитаемый реестр требований](../compliance/requirements.json)
- [Реестр нормативных источников](../compliance/sources/index.json)
- [Правила ведения покрытия](../CONTRIBUTING.md)

## Структура

```text
src/ariadne_mark/   # watermark, provenance, signing, video, registry,
                   # verification, disclosure, pipeline
apps/verifier/     # публичный интерфейс и API проверки
tests/             # проверки по соответствующим требованиям
benchmarks/        # устойчивость, качество, затем performance
compliance/        # requirements, sources, versioned profiles, coverage
docs/              # compliance, implementation, operations, benchmarks
```

Первая область реализации: изображения и видео, CPU-first, ЕС и Калифорния. Самостоятельная маркировка музыки/аудиофайлов вне первого scope. Поддержка синтетического аудио внутри видео требует отдельного решения до заявления полного покрытия видео.

Полноценные профили законодательства и границы поддержки публикуются только после проверки. Юридические выводы, тексты первоисточников и наши технические решения различаются явно.

## Проверка связности структуры

```sh
python3 scripts/check_requirements.py
```

Проверяет пути, ссылки на источники и статусы. Не запускает watermarking и не подтверждает compliance.

Организация: https://github.com/ariadne-mark. Основной репозиторий: https://github.com/ariadne-mark/ariadne-mark. Каркас опубликован; лицензия исходного кода и нашей документации — Apache-2.0. Сторонние материалы сохраняют собственные условия использования.

В 0.4 добавлен [планировщик требований ЕС/Калифорнии](compliance/applicability.md): `ariadne profile check` показывает настройки, недостающие действия и вопросы для проверки. `mark --profile` применяет конфигурацию и сохраняет оценку в receipt. Это не автоматическое юридическое заключение.

## Проверка C2PA перед запуском

`ariadne runtime check` проверяет Python-пакет, фактически загруженную native
библиотеку, её версию и SHA-256. Поддержанная media-среда: Linux x86-64,
Python 3.12, c2pa-python 0.38.3 / native 0.91.11. Несовпадение останавливает
media-операции и запуск verifier; core-конструктор без signing identity остаётся ленивым; проверки records/profiles не требуют native.
См. [диагностику runtime](operations/c2pa-runtime.md). Режимы 5s/2s/Resilient
сохранены. Короткий ролик может потерять единственное окно после обрезки;
его длительность сама по себе не означает провал свежей маркировки.

Установка из wheel: `pip install --no-deps /path/to/ariadne_mark-0.7.3b2-py3-none-any.whl`,
затем `ariadne setup media --fetch-models` в Linux x86-64 / Python 3.12 virtualenv
с установленными FFmpeg/ffprobe и Node/npm. Для видео без Torch/NumPy/Python
TrustMark: `ariadne setup video --fetch-models`. Установщик использует hash-lock
ресурсы внутри wheel; C2PA/native pins сохраняются.
