# GitLab CI/CD для HH Operations Assistant

Этот документ объясняет pipeline проекта и помогает настроить его с нуля.
Pipeline находится в `.gitlab-ci.yml`; комментарии рядом с jobs являются частью
документации и должны обновляться вместе с конфигурацией.

## 1. Что делает pipeline

```text
verify                          build                    deploy
├─ python_compile        ┐
├─ unit_tests            ├──▶ build_container ──▶ deploy_staging (manual, main)
└─ application_smoke_test┘                      └─▶ deploy_production (manual, tag)
```

- `python_compile` проверяет синтаксис Python.
- `unit_tests` запускает `unittest` без реальных запросов к HH и LM Studio.
- `application_smoke_test` поднимает HTTP-сервис с временной SQLite БД и
  проверяет главную страницу.
- `build_container` собирает image, повторно запускает тесты внутри него и
  публикует image в GitLab Container Registry.
- `deploy_staging` вручную развёртывает default-ветку.
- `deploy_production` появляется только в pipeline Git-тега и запускается
  вручную.

Merge request проверяется и получает image с тегом commit SHA. Тег `latest`
обновляется исключительно из default-ветки. Git tag, например `v1.2.0`, создаёт
одноимённый Docker tag.

## Быстрый путь: сначала одна staging-VM

Две VM сразу не обязательны. Рекомендуемый учебный порядок:

1. Поднять одну Ubuntu 24.04 VM для `staging`.
2. Настроить полный путь `push → test → build → registry → staging`.
3. Несколько раз выполнить deploy и rollback.
4. После этого клонировать схему на отдельную production-VM.

GitLab Runner — отдельная роль. Если в GitLab уже есть доступный Docker Runner,
третья VM не нужна. Deployment-сервер не обязан быть Runner и не получает
исходный код: он скачивает готовый image из Container Registry.

### Шаг 1. Сеть staging-VM

VM должна:

- принимать SSH от GitLab Runner на TCP-порту 22;
- иметь исходящий HTTPS-доступ к GitLab Container Registry;
- иметь сетевой доступ к LM Studio;
- принимать трафик пользователей через reverse proxy или порт приложения.

Для первого закрытого теста можно использовать IP VM и порт 8080. Не открывайте
его в интернет: web-интерфейс приложения не имеет собственной авторизации.

### Шаг 2. Установка Docker на Ubuntu

Установите Docker из официального apt-репозитория:

```bash
sudo apt update
sudo apt install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
  -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc

echo "Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc" | \
  sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null

sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io \
  docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
sudo docker run --rm hello-world
```

Если VM работает не на Ubuntu, используйте инструкцию Docker именно для её ОС.

### Шаг 3. Deployment-пользователь и каталоги

```bash
sudo adduser --disabled-password --gecos "" deploy
sudo usermod -aG docker deploy
sudo install -d -m 750 -o deploy -g deploy /opt/hh-assistant
sudo install -d -m 750 -o 10001 -g deploy /opt/hh-assistant/data
sudo touch /opt/hh-assistant/.env
sudo chown deploy:deploy /opt/hh-assistant/.env
sudo chmod 600 /opt/hh-assistant/.env
```

Членство в группе `docker` фактически даёт root-доступ к VM. Пользователь
`deploy` должен быть отдельной технической учётной записью без пароля и без
интерактивных задач.

### Шаг 4. SSH-ключ для pipeline

На своей административной машине создайте отдельный ключ:

```bash
ssh-keygen -t ed25519 -C "gitlab-ci-hhru" -f ./hhru_deploy_key
ssh-copy-id -i ./hhru_deploy_key.pub deploy@STAGING_IP
ssh -i ./hhru_deploy_key deploy@STAGING_IP 'docker version'
```

Не задавайте passphrase для полностью автоматического CI-ключа. Закройте ключу
доступ ко всем серверам, кроме deployment-VM.

Получите fingerprint SSH-сервера через консоль VM:

```bash
sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

На административной машине получите строку `known_hosts` и вручную сравните её
fingerprint с предыдущей командой:

```bash
ssh-keyscan -t ed25519 STAGING_IP > hhru_known_hosts
ssh-keygen -lf hhru_known_hosts
```

### Шаг 5. Настройки приложения на VM

Откройте `/opt/hh-assistant/.env` и заполните реальные значения:

```dotenv
HH_CLIENT_ID=...
HH_CLIENT_SECRET=...
HH_REDIRECT_URI=http://STAGING_IP:8080/api/auth/callback
HH_USER_AGENT=HHOperationsAssistant/1.0 your-email@example.com
```

Callback должен в точности совпадать с callback приложения в настройках hh.ru.
При подключении домена и HTTPS замените URI на публичный HTTPS-адрес.

### Шаг 6. Deploy Token в GitLab

Откройте **Settings → Repository → Deploy tokens**, создайте token с именем
`hhru-deployer` и единственным scope `read_registry`. Сразу сохраните username и
token: после закрытия страницы секрет повторно не показывается.

### Шаг 7. Variables для первого staging deploy

В **Settings → CI/CD → Variables** добавьте:

```text
DEPLOY_SSH_PRIVATE_KEY   File      содержимое hhru_deploy_key
SSH_KNOWN_HOSTS          File      содержимое hhru_known_hosts
DEPLOY_REGISTRY_USER     Variable  username Deploy Token
DEPLOY_REGISTRY_PASSWORD Variable  значение Deploy Token
STAGING_HOST             Variable  IP или DNS staging-VM
STAGING_USER             Variable  deploy
STAGING_PORT             Variable  22
STAGING_BIND             Variable  0.0.0.0:8080
STAGING_HEALTH_PORT      Variable  8080
STAGING_URL              Variable  http://STAGING_IP:8080
```

Для секретов отключите **Expand variable reference**. Registry password сделайте
`Masked and hidden`. SSH-переменные должны иметь тип **File**, потому что pipeline
ожидает в них путь к временному файлу. Добавьте завершающий перевод строки в
приватный ключ.

### Шаг 8. Первый запуск

1. Сделайте commit и push изменений pipeline в feature-ветку.
2. Создайте merge request и дождитесь `python_compile`, `unit_tests`,
   `application_smoke_test` и `build_container`.
3. Проверьте image в **Deploy → Container Registry**.
4. Выполните merge в default-ветку.
5. Откройте новый pipeline и нажмите Play у `deploy_staging`.
6. Проверьте `http://STAGING_IP:8080` и войдите через HH.
7. На VM проверьте состояние:

   ```bash
   docker ps --filter name=hh-assistant
   docker logs --tail 100 hh-assistant
   docker inspect hh-assistant --format '{{.Config.Image}}'
   ```

После успешного staging повторите шаги 1–7 для production, используя отдельную
VM и переменные с префиксом `PRODUCTION_`. Production запускается только из
Git-тега и вручную.

## 2. Основные понятия

- **Pipeline** — один запуск автоматизации для commit, branch, tag или MR.
- **Stage** — фаза. Следующая начинается после успеха предыдущей.
- **Job** — отдельная команда на GitLab Runner.
- **Runner** — машина или контейнер, который реально выполняет job.
- **Image** — среда job, например `python:3.12-slim`.
- **Artifact** — сохраняемый GitLab результат job. Здесь основной долговечный
  результат — image в Container Registry.
- **Cache** — необязательный ускоритель. Здесь кэшируются Python-пакеты.
- **Environment** — именованное окружение GitLab (`staging`, `production`).
- **Resource group** — блокировка двух одновременных deploy одного окружения.

## 3. Требования к GitLab Runner

Назначьте project Runner следующие параметры:

```text
Tags: docker
Run untagged jobs: выключить
```

В `.gitlab-ci.yml` тег `docker` задан глобально через `default: tags`, поэтому
каждый job попадёт только на Docker executor. Не назначайте тег `docker`
существующему Shell Runner: Shell executor игнорирует директиву `image:` и на
нём проверки завершаются ошибкой `python: command not found`.

Проверочные jobs работают на обычном Docker Runner. Сборка использует Docker in
Docker, поэтому Runner должен разрешать privileged services.

Фрагмент `config.toml` GitLab Runner:

```toml
[[runners]]
  executor = "docker"

  [runners.docker]
    image = "alpine:3.21"
    privileged = true
    volumes = ["/cache"]
```

После изменения конфигурации перезапустите Runner. Если организация запрещает
privileged mode, Docker-in-Docker следует заменить на rootless BuildKit.

У проекта должен быть включён Container Registry. Предопределённые переменные
`CI_REGISTRY`, `CI_REGISTRY_IMAGE`, `CI_REGISTRY_USER` и
`CI_REGISTRY_PASSWORD` GitLab выдаёт build job автоматически.

Файл `.dockerignore` исключает из build context `.env`, `data/`, `.auth/` и
Git-метаданные. Не удаляйте эти правила: иначе локальная Docker-сборка способна
запечь OAuth-токены и SQLite БД внутрь image.

## 4. Подготовка deployment-сервера

На staging и production нужен Linux-сервер с Docker и SSH-пользователем,
который имеет право выполнять `docker pull`, `docker run` и `docker rm`.

Один раз на каждом сервере выполните:

```bash
sudo install -d -m 750 -o DEPLOY_USER -g DEPLOY_USER /opt/hh-assistant
sudo install -d -m 750 -o 10001 -g DEPLOY_USER /opt/hh-assistant/data
sudoedit /opt/hh-assistant/.env
```

Замените `DEPLOY_USER` реальным системным пользователем. В `.env` храните:

```dotenv
HH_CLIENT_ID=...
HH_CLIENT_SECRET=...
HH_REDIRECT_URI=https://staging.example.com/api/auth/callback
HH_USER_AGENT=HHOperationsAssistant/1.0 admin@example.com
```

Защитите файл:

```bash
chmod 600 /opt/hh-assistant/.env
```

LM Studio URL и модель сохраняются приложением в SQLite. Сервер приложения
должен иметь сетевой доступ к LM Studio. Каталог `data` переживает замену
контейнера и содержит OAuth-токены, cookies и результаты — настройте его backup.

Для публичного сервиса поставьте перед портом 8080 reverse proxy с HTTPS и
дополнительной авторизацией. Само приложение не защищает web-интерфейс.

## 5. GitLab CI/CD Variables

Откройте **Settings → CI/CD → Variables**. Секреты отмечайте `Masked`, а
production-секреты — также `Protected`.

Общие переменные:

| Variable | Type | Назначение |
|---|---|---|
| `DEPLOY_SSH_PRIVATE_KEY` | File | Приватный Ed25519-ключ CI-пользователя |
| `SSH_KNOWN_HOSTS` | File | Проверенные host keys серверов |
| `CI_REGISTRY_USER` | Автоматическая | Пользователь Registry текущего job |
| `CI_REGISTRY_PASSWORD` | Автоматическая | Временный токен Registry текущего job |
| `RELEASE_IMAGE` | Variable, optional | Image для ручного rollback |

Staging:

| Variable | Пример |
|---|---|
| `STAGING_HOST` | `stage.example.com` |
| `STAGING_USER` | `deploy` |
| `STAGING_PORT` | `22` |
| `STAGING_BIND` | `127.0.0.1:8081` |
| `STAGING_HEALTH_PORT` | `8081` |
| `STAGING_URL` | `https://stage.example.com` |

Production использует те же суффиксы:

`PRODUCTION_HOST`, `PRODUCTION_USER`, `PRODUCTION_PORT`, `PRODUCTION_BIND`,
`PRODUCTION_HEALTH_PORT`, `PRODUCTION_URL`.

Если Docker публикуется прямо наружу, bind может быть `0.0.0.0:8080`. За reverse
proxy безопаснее использовать `127.0.0.1:8080`. Health-порт должен совпадать с
host-портом из `STAGING_BIND` или `PRODUCTION_BIND`.

### Создание SSH_KNOWN_HOSTS

Получите ключ через доверенный административный канал и сверьте fingerprint.
После проверки сохраните строку `known_hosts` в variable типа **File**. Не
выполняйте непроверенный `ssh-keyscan` внутри pipeline: это убирает защиту от
подмены сервера.

### Авторизация Registry при деплое

Текущий deploy-шаблон использует встроенные `CI_REGISTRY_USER` и
`CI_REGISTRY_PASSWORD`. Создавать их вручную не нужно. Токен действует только
во время job: login и pull выполняются в этом же job. Запуск уже скачанного
контейнера после завершения job не требует действующего токена.

Ранее описанные в этом документе `DEPLOY_REGISTRY_USER` и
`DEPLOY_REGISTRY_PASSWORD` больше не используются шаблоном. Deploy Token с
`read_registry` нужен только для отдельного доступа вне CI. Для образов другого
проекта нужно отдельно настроить доступ job token.

Источник: https://docs.gitlab.com/ci/variables/predefined_variables/

## 6. Когда запускаются jobs

| Событие | Проверки | Сборка image | Staging | Production |
|---|---:|---:|---:|---:|
| Обычная feature-ветка | да | нет | нет | нет |
| Merge request | да | да | нет | нет |
| Default branch | да | да + `latest` | вручную | нет |
| Git tag | да | да + tag | нет | вручную |

Deploy job не появляется, пока соответствующий `*_HOST` не задан. Это позволяет
подключить pipeline раньше серверов.

## 7. Обычный релиз

1. Создайте feature-ветку и merge request.
2. Дождитесь зелёного pipeline.
3. Выполните merge в default-ветку.
4. В pipeline default-ветки вручную запустите `deploy_staging`.
5. Проверьте staging.
6. Создайте защищённый tag и отправьте его:

   ```bash
   git tag -a v1.0.0 -m "Release v1.0.0"
   git push origin v1.0.0
   ```

7. В pipeline тега вручную запустите `deploy_production`.

В **Settings → CI/CD → Protected environments** ограничьте запуск production
для Maintainers. Теги релизов также сделайте protected.

## 8. Rollback

Каждый commit публикуется с immutable тегом `$CI_COMMIT_SHA`, поэтому старый
image не перезаписывается. Найдите нужный SHA или tag в **Deploy → Container
Registry**, затем запустите pipeline вручную с variable:

```text
RELEASE_IMAGE=registry.example.com/group/hhru:<старый-SHA-или-tag>
```

Запустите нужный deploy job. SQLite остаётся в `/opt/hh-assistant/data`, поэтому
откат image не удаляет данные. Если новая версия мигрировала схему несовместимо,
потребуется восстановление резервной копии БД.

Обычный deploy также запоминает image работающего контейнера. Если новый
контейнер не проходит health check за 30 секунд, pipeline автоматически запускает
предыдущий image и завершается ошибкой, чтобы сбой оставался заметен.

## 9. Диагностика

- **Job pending** — нет подходящего активного Runner.
- **Cannot connect to docker daemon** — Runner не разрешает privileged DinD.
- **Registry login failed** — проверьте Registry или Deploy Token.
- **Host key verification failed** — неверный `SSH_KNOWN_HOSTS`.
- **Permission denied (publickey)** — неправильный SSH-ключ или его public key
  отсутствует в `authorized_keys`.
- **Deploy health check failed** — на сервере выполните:

  ```bash
  docker ps -a --filter name=hh-assistant
  docker logs --tail 200 hh-assistant
  docker inspect hh-assistant
  ```

- **Deploy job отсутствует** — не задан `STAGING_HOST`/`PRODUCTION_HOST` либо
  pipeline запущен не для default-ветки/tag.

Перед commit проверяйте YAML через **Build → Pipeline editor → Validate**. Эта
проверка понимает GitLab `rules`, `extends` и предопределённые переменные лучше,
чем обычный YAML parser.

## 10. Правила безопасности

- Никогда не коммитьте `.env`, SQLite БД, OAuth tokens и browser cookies.
- Не печатайте секреты командами `echo`, `env` или `set -x`.
- Используйте отдельные staging/production ключи и environment-scoped variables.
- Ограничьте Deploy Token правом `read_registry`.
- Защитите default branch, release tags и production environment.
- Настройте retention старых images, сохраняя несколько версий для rollback.
- Регулярно создавайте зашифрованные backups `/opt/hh-assistant/data`.

## Официальные справочные материалы

- Docker Engine на Ubuntu: <https://docs.docker.com/engine/install/ubuntu/>
- GitLab CI/CD variables: <https://docs.gitlab.com/ci/variables/>
- GitLab Deploy Tokens: <https://docs.gitlab.com/user/project/deploy_tokens/>
- GitLab CI/CD YAML: <https://docs.gitlab.com/ci/yaml/>

### Владелец каталога SQLite

Образ запускает приложение с UID `10001` (Dockerfile: `USER assistant`).
Каталог bind mount `/opt/hh-assistant/data` должен быть доступен этому UID
на запись. Владение пользователя SSH `deploy` не даёт приложению такой доступ.
11 сентября владелец пустого каталога на staging исправлен на `10001`;
контейнер запущен, SQLite создана, HTTP-проверка прошла.
