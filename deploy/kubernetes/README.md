# HH Assistant в локальном Kubernetes

Комплект для kubeadm-кластера с containerd и Flannel:

- `master`: `192.168.1.201`;
- `node1`: `192.168.1.101`, приложение и SQLite;
- `node2`: `192.168.1.102`;
- LM Studio на ПК: `http://198.18.0.1:1234/v1`;
- интерфейс: `http://192.168.1.101:30080`.

Одна реплика, обновления через `Recreate` с коротким простоем. Redis,
PostgreSQL, Ingress и динамический provisioner не требуются.
Манифесты применяются через встроенный в kubectl Kustomize.
Команды kubectl ниже выполняются на master из корня копии этого репозитория.

## 1. Образ и доступ к registry

Существующий GitLab pipeline публикует образ с тегом commit SHA. В
`kustomization.yaml` укажите фактический адрес из `CI_REGISTRY_IMAGE` в
`newName` и тег уже собранного образа в `newTag`. Значение
`REPLACE_WITH_COMMIT_SHA` обязательно заменить. Используйте неизменяемый тег,
а не `latest`. Сборку можно оставить в существующем CI; SSH deploy jobs для
запуска в Kubernetes выполнять не нужно.

Проверьте, что ноды могут разрешить имя registry, подключиться к его порту и
доверяют его TLS-сертификату. Настройки Docker-in-Docker из CI не настраивают
containerd нод. Если registry работает по HTTP, отдельно настройте доступ
containerd к этому registry на нодах. Secret содержит учётные данные, но не
включает HTTP и не исправляет DNS. При `ImagePullBackOff` сначала смотрите
события Pod: там различаются ошибки DNS, TLS и авторизации.

Создайте namespace:

```bash
kubectl apply -f deploy/kubernetes/namespace.yaml
```

Для закрытого registry нужен GitLab Deploy Token с `read_registry`, который
продолжит работать после завершения pipeline. Не используйте короткоживущий
пароль CI job для постоянного imagePullSecret.

На машине с Docker CLI и kubectl можно создать Secret следующим образом.
Укажите настоящий адрес registry и имя Deploy Token. Пароль вводится в
интерактивном запросе Docker и не попадает в команду:

```bash
registry_auth_dir=$(mktemp -d)
chmod 700 "$registry_auth_dir"
docker --config "$registry_auth_dir" login gitlab.example.com:5050 --username YOUR_DEPLOY_TOKEN_USERNAME
kubectl -n hh-assistant create secret generic gitlab-registry \
  --type=kubernetes.io/dockerconfigjson \
  --from-file=.dockerconfigjson="$registry_auth_dir/config.json" \
  --dry-run=client -o yaml | kubectl apply -f -
rm -rf -- "$registry_auth_dir"
```

Docker daemon для `docker login` не требуется. Альтернатива: используйте уже
подготовленный Docker config с полем `auths` и учётными данными; конфиг,
ссылающийся только на внешний credential helper, для Secret не подходит.
Для публичного registry удалите `imagePullSecrets` из Deployment.

## 2. Каталог на node1

Выполните **на node1**:

```bash
install -d -m 0700 -o 10001 -g 10001 /var/lib/hh-assistant/data
df -h /var/lib/hh-assistant/data
```

Каталог должен находиться на постоянном диске VM. `5Gi` в PV — заявленная
ёмкость, а не ограничение размера обычного каталога; контролируйте свободное
место на файловой системе. UID/GID `10001` соответствуют настройкам Pod.

StorageClass `hh-local` использует `no-provisioner` и `WaitForFirstConsumer`:
том создаётся вручную, PVC может оставаться Pending до появления Pod.
PV зарезервирован для PVC `hh-assistant/hh-assistant-data` и привязан к
`node1`. При недоступности node1 данные на node2 не появятся.
`ReadWriteOnce` не является блокировкой от двух процессов на одной ноде.
Не увеличивайте `replicas` и не запускайте второй экземпляр с этой базой.

## 3. Настройки и данные

В `configmap.yaml` замените контакт в `HH_USER_AGENT`. При изменении адреса
интерфейса поправьте `HH_REDIRECT_URI`; для обычного OAuth приложения HH
этот адрес также должен совпадать с зарегистрированным callback.

Для встроенного браузерного входа `hh-assistant-secrets` необязателен.
Если используете собственное OAuth приложение, создайте локальный файл
`.env.k8s` с правами `0600`, содержащий только:

```dotenv
HH_CLIENT_ID=your-client-id
HH_CLIENT_SECRET=your-client-secret
```

Создайте Secret, не добавляя файл в Git:

```bash
kubectl -n hh-assistant create secret generic hh-assistant-secrets \
  --from-env-file=.env.k8s --dry-run=client -o yaml | kubectl apply -f -
```

При пустом каталоге приложение создаст новую SQLite БД: потребуется войти в
HH и выбрать резюме. По умолчанию worker выключен, dry-run включён.
LM Studio URL настраивается через интерфейс и хранится в SQLite;
переменной `LM_STUDIO_URL` приложение сейчас не читает. Укажите
`http://198.18.0.1:1234/v1` и нужную модель.

### Перенос существующей базы вместо пустой

Каталог `data/` исключён из Git и Docker image. Git-копия проекта не содержит
токенов, настроек и истории. Дополнительную резервную копию эти инструкции
не создают.

Если нужны существующие данные, выполните перенос **до первого запуска Pod**,
при остановленном исходном приложении и пустом целевом каталоге.
На исходной машине из корня проекта:

```bash
scp -r data/. root@192.168.1.101:/var/lib/hh-assistant/data/
```

На node1 отключите автозапуск и отправку только в перенесённой базе:

```bash
python3 - <<'PY'
import json
import sqlite3
from pathlib import Path

path = Path('/var/lib/hh-assistant/data/hh-assistant.db')
if not path.is_file():
    raise SystemExit('Сначала скопируйте существующую базу')
with sqlite3.connect(str(path)) as db:
    check = db.execute('PRAGMA integrity_check').fetchall()
    if check != [('ok',)]:
        raise SystemExit(f'Ошибка целостности базы: {check}')
    row = db.execute('SELECT value FROM kv WHERE key=?', ('settings',)).fetchone()
    settings = json.loads(row[0]) if row else {}
    settings.update(dry_run=True, auto_apply=False)
    for key, value in [('settings', settings), ('worker_enabled', False)]:
        db.execute(
            'INSERT INTO kv(key,value) VALUES(?,?) '
            'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            (key, json.dumps(value, ensure_ascii=False)),
        )
print('База проверена; worker выключен, dry-run включён')
PY
chown -R 10001:10001 /var/lib/hh-assistant/data
```

Исходная база при этом не изменяется. После запуска проверьте историю,
настройки и состояние авторизации перед включением worker.

## 4. Проверка и запуск

После настройки образа и ConfigMap:

```bash
kubectl kustomize deploy/kubernetes
kubectl apply --dry-run=server -k deploy/kubernetes
kubectl apply -k deploy/kubernetes
kubectl -n hh-assistant rollout status deployment/hh-assistant --timeout=600s
kubectl -n hh-assistant get pods,pvc,svc -o wide
kubectl -n hh-assistant logs deployment/hh-assistant --tail=100
```

Проверка LM Studio **из приложения в Pod**:

```bash
kubectl -n hh-assistant exec deployment/hh-assistant -- python -c \
  'import urllib.request; r=urllib.request.urlopen("http://198.18.0.1:1234/v1/models", timeout=10); print(r.status); print(r.read().decode())'
```

Если LM Studio требует API-ключ, этот запрос вернёт 401; текущий клиент
приложения также не передаёт ключ LM Studio и потребует отдельной доработки.

Откройте `http://192.168.1.101:30080`. NodePort может быть доступен и на
других адресах нод; ограничьте TCP/30080 доверенной LAN на сетевом экране.
Встроенной авторизации пользователей веб-интерфейса нет.
Для проверки без доступа к NodePort:

```bash
kubectl -n hh-assistant port-forward service/hh-assistant 8080:8080
```

Тогда интерфейс доступен на `http://127.0.0.1:8080` на машине с этой командой.
Проверьте браузерный вход через Chromium и поиск в dry-run. Requests
`250m/512Mi`, limits `1500m/2Gi` — начальные значения; tmpfs `/dev/shm`
ограничен 256Mi и расходует память контейнера.

## 5. Обновление и ограничения текущего приложения

Перед обновлением остановите поиск в интерфейсе и дождитесь завершения
текущей операции. Измените `newTag` на SHA опубликованного образа и выполните:

```bash
kubectl apply -k deploy/kubernetes
kubectl -n hh-assistant rollout status deployment/hh-assistant --timeout=600s
```

После изменения только ConfigMap или Secret нужно также выполнить:

```bash
kubectl -n hh-assistant rollout restart deployment/hh-assistant
kubectl -n hh-assistant rollout status deployment/hh-assistant --timeout=600s
```

Для отката укажите прежний SHA в `kustomization.yaml` и повторите apply.
Откат образа не откатывает данные и требует совместимости версии со схемой БД.
`Recreate` предотвращает перекрытие реплик при штатном обновлении Deployment,
но не даёт полной защиты от двух процессов при сетевом разделении или
принудительном удалении Pod. Не делайте force-delete Pod на недоступной
ноде, пока не убедитесь, что старый процесс завершён.

Манифесты совместимы с текущим приложением без изменения Python-кода:

- Probes обращаются к `/`, проверяя локальную выдачу HTTP. Они не проверяют
  работоспособность worker или SQLite. `/api/state` для probes не используется,
  поскольку он обращается к HH.
- Отдельные `/healthz`, `/readyz` и корректная обработка `SIGTERM` пока не
  реализованы. `terminationGracePeriodSeconds: 90` само по себе не добавляет
  ожидание worker: текущий процесс может завершиться сразу по сигналу.
  Прерванная отправка после рестарта может перейти в `needs_review`;
  такие отклики нужно проверить перед повторными действиями.
- `Retain` сохраняет том после удаления PVC, но не защищает от потери диска
  VM. Для повторного использования Released PV требуется ручная работа с
  привязкой к старому PVC. Не удаляйте namespace/PVC для обычного обновления.
- Существующий GitLab CI пока только собирает образ и умеет SSH deploy;
  автоматический deploy в Kubernetes этим комплектом не добавляется.

При проблемах:

```bash
kubectl -n hh-assistant get events --sort-by=.metadata.creationTimestamp
kubectl -n hh-assistant describe pod -l app.kubernetes.io/name=hh-assistant
kubectl -n hh-assistant describe pvc hh-assistant-data
kubectl describe pv hh-assistant-data-node1
```

Основания для выбранных настроек:
[local volumes](https://kubernetes.io/docs/concepts/storage/volumes/#local),
[Kustomize](https://kubernetes.io/docs/tasks/manage-kubernetes-objects/kustomization/).
