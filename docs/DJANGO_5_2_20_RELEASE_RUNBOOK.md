# SEC-02B Django 5.2.20 release runbook

## Release scope

The patch sets `Django==5.2.20` in `requirements/base.txt`. The local and production requirements both include that file. The production code baseline is `34331b1e381401bfca5e98b569ae5dedc9c79099`. This dependency can be applied independently of application code on staging and training after verifying each host's own deployed commit and settings. Keep each environment on its approved application revision and record the exact revision paired with the wheel. A later source release should publish the pin for reproducible rebuilds.

The approved deployment dependency delta is **Django only**. The preflight inventory from each running environment is authoritative for every other package. The Windows developer inventory is local compatibility evidence. The Ubuntu host inventories and service mappings still need to be captured by the release operator. The disposable Windows Python 3.14.3 build resolved 38 runtime packages, including PyMySQL 1.2.4, redis 8.2.1, Channels 4.3.2, channels-redis 4.3.0, Daphne 4.2.3 and Gunicorn 27.0.1. The full local inventory and wheel hashes are in .venv/sec02b/windows-python314.lock and .venv/sec02b/SHA256SUMS.

## Artifacts

Verify SHA-256 against PyPI and retain the two wheels needed for the target host.

| Purpose | Wheel | SHA-256 |
|---|---|---|
| Patch | `django-5.2.20-py3-none-any.whl` | `3b06f7a4843dea6bc14e33daf2044a40dc6df8c2105765ea03a29c64b61be0e0` |
| Production rollback | `django-5.2.14-py3-none-any.whl` | `6f712143bd3064310d1f50fac859c3e9a274bdcfc9595339853be7779297fc76` |
| Staging and Training rollback | `django-5.2.15-py3-none-any.whl` | `0eb4a9bb1853a35b0286dbc6d916bd352c8c2687195a7f2d6f80cefd840e4970` |

Wheel records [5.2.20](https://pypi.org/project/Django/5.2.20/#files), [5.2.14](https://pypi.org/project/Django/5.2.14/#files), [5.2.15](https://pypi.org/project/Django/5.2.15/#files).

## Per-host preparation

1. Under the approved maintenance procedure, identify the checkout, its exact HEAD and Git status, each service that imports Django, its executable, interpreter, and environment file. Include Gunicorn, Daphne/ASGI, schedulers and recurring jobs where enabled. Verify the application interpreter and Python version from the service, then import Django with that interpreter and record its version and module path. Confirm the expected old Django version for the target host.
2. Use a restricted release directory outside the checkout. Record `python -m pip freeze --all`, `python -m pip check`, and the current Python, database and Redis versions. Review package/runtime prerequisites on that host. Use its service interpreter for all package commands. Avoid the general `ops/scripts/deploy_release.sh` for this release because it follows a branch, resolves dependencies and applies migrations.
3. Record the original virtual environment path and prepare a rollback copy if host policy requires a complete backup. Archive the venv outside itself, preserve symlinks and file ownership, and verify the archive checksum and listing. A checked, pre-positioned old Django wheel and the original freeze inventory provide the equivalent dependency rollback for this single-wheel change. Verify both wheel hashes before changing anything.
4. Use the same Django settings and database target as the service for the read-only migration assessment. Check `manage.py migrate --plan`. On the production baseline, all 30 bundled Django migration source files match 5.2.14 and 5.2.15, and TMP introduces no migration. An unexpected host plan requires investigation as existing deployment drift. Stage and training may be at different application revisions. All 135 bundled Django static files also match both installed versions, so the wheel change does not require collecting static files. Clear affected HTTP response cache entries if deployed settings actually enable a cache path affected by the advisory. Preserve unrelated Redis keys, sessions and channel state.

### Install and verify the one authorized dependency

Save a release directory file named `django-5.2.20.lock` with this exact line.

```text
Django==5.2.20 --hash=sha256:3b06f7a4843dea6bc14e33daf2044a40dc6df8c2105765ea03a29c64b61be0e0
```

With `expected_django` set to the verified old version, `venv_python` set to the verified service interpreter and `release_dir` set to the secured directory holding the wheel and lock, capture before/after inventories and verify them before resuming traffic.

```bash
set -eu
test ! -e "$release_dir/before.freeze"
"$venv_python" -c 'import django,sys; print(django.get_version(), django.__file__); assert django.get_version() == sys.argv[1]' "$expected_django"
"$venv_python" -m pip freeze --all > "$release_dir/before.freeze"
"$venv_python" -m pip check
"$venv_python" -m pip install --no-index --no-deps --require-hashes   --find-links "$release_dir" -r "$release_dir/django-5.2.20.lock"
"$venv_python" -c 'import django; print(django.get_version(), django.__file__); assert django.get_version() == "5.2.20"'
"$venv_python" -m pip freeze --all > "$release_dir/after.freeze"
diff -u <(grep -viE '^django==' "$release_dir/before.freeze")         <(grep -viE '^django==' "$release_dir/after.freeze")
"$venv_python" -m pip check
```

Run `manage.py check` and `manage.py migrate --plan` with the verified environment, and retain the outputs. Check Gunicorn app loading on Ubuntu with the installed interpreter and actual service configuration, then resume or restart the authorized units under the change window. Verify active unit state, expected sockets, worker startup logs, TLS/HTTPS, and Django 5.2.20 in the service interpreter. Check a normal HTTP and WebSocket interaction in deployments using Daphne and Redis.

## Environment procedures

### Staging

1. Verify Django **5.2.15**, record Staging HEAD, and verify the active Staging paths, venv, units, database and Redis namespace. The repository supplies separate staging Gunicorn and ASGI units. Use the installed units as the source of truth.
2. Perform the preparation, one-wheel install, and service checks above. Run the full browser smoke below with disposable Staging fixtures. Record all before/after evidence and confirm rollback artifacts for 5.2.15.
3. Accept Staging before scheduling Training. Retain the exact patch wheel and hash for subsequent environments.

### Training

1. Verify Django **5.2.15**, record Training HEAD and have the operator identify the actual Training units and isolated settings. Confirm the Training database and cache targets before proceeding.
2. Perform the preparation, install and service checks with the same verified patch wheel. Run browser smoke using disposable Training accounts and data. Exercise instructor and student login, scoped exam/attendance views, and the training Grade Book submission/reopen scenario.
3. Record results and the 5.2.15 rollback artifact. Route failures through the Training rollback procedure before seeking Production approval.

### Production

1. Require a separate change window after Staging and Training acceptance. Verify Django **5.2.14**, detached clean HEAD `34331b1e381401bfca5e98b569ae5dedc9c79099`, service identity, exact inventory and verified rollback wheel.
2. Apply the one-wheel change and verify the expected version, no other package changes, Django checks, migration plan and service startup. Use existing authorized test accounts and read-only or otherwise explicitly approved browser actions.
3. Check portal and proxy logs for unexpected errors during the post-change observation window. Record owner acceptance and keep the baseline inventory and 5.2.14 rollback artifacts with the change record.

## Browser smoke

- Authenticate and sign out in Admin, Faculty and Student portals. Verify session behavior, normal redirects and denied actions with the intended scoped roles. Check one legitimate campus switch and one denied cross-scope access.
- Open Admin list, create and edit screens. On Staging and Training, submit one authorized disposable record through the normal flow. Verify that denied actions stay hidden and direct requests stay blocked.
- In Grade Book, open Activities, Scores and Summary. With disposable Staging and Training data, save a score and exercise permitted submission and reopen. Verify locked or denied paths.
- Open a released Exam Builder questionnaire and answer key for the authorized campus, Faculty Attendance daily checklist and an export, and the Student Portal's own grades and attendance. Confirm out-of-scope records stay inaccessible.
- Preview a standard CSV or document import, and download a permitted export. Confirm file name, content type and expected content. Where enabled, check a managed QuiTizz connection, live update and scope-safe logout.

## Rollback

If the preflight, inventory, startup or smoke checks fail, pause traffic under the approved procedure. With the original wheel hash verified, prepare an old-version lock line using the matching artifact table entry. Use the offline pip install command with `--force-reinstall` and the old lock. If a full backup is used, restore it at the original path so the launchers and service references resolve correctly. Confirm the imported old version, run `pip check`, and compare the complete freeze inventory against `before.freeze`. Resume the original units and repeat service, browser and log checks. The single-wheel patch has no migration reversal step.

## Advisory applicability

| Release | Applicability to this baseline |
|---|---|
| [5.2.13](https://docs.djangoproject.com/en/5.2/releases/5.2.13/) and [5.2.14](https://docs.djangoproject.com/en/5.2/releases/5.2.14/) | These are already present in the operational 5.2.14 and 5.2.15 installs. The reported 5.2.12 development install also gains ASGI header and upload-limit fixes, admin form authorization fixes, multipart handling improvements and session/cache hardening. |
| [5.2.15](https://docs.djangoproject.com/en/5.2/releases/5.2.15/) | Production gains signed-cookie, STARTTLS and response-cache hardening. Django sessions use their default database backend and the base settings do not install Django response-cache middleware. If the target uses STARTTLS, confirm approved mail delivery through that host's configured transport. |
| [5.2.16](https://docs.djangoproject.com/en/5.2/releases/5.2.16/) and [5.2.17](https://docs.djangoproject.com/en/5.2/releases/5.2.17/) | Language validation and Django admin link display are compatibility surfaces. The repository uses the MariaDB/SQLite backends and has no identified GeoDjango/GDAL app use or direct `DomainNameValidator` call site. |
| [5.2.18](https://docs.djangoproject.com/en/5.2/releases/5.2.18/) | CVE-2026-84429 applies to the reported 5.2.12, 5.2.14 and 5.2.15 installs. The patched parser is shared by normal content negotiation and uploads. The identified TMP model formset in Orientation Feedback uses the default BigAutoField. Verify TMP business permissions separately through the scoped portal smoke. |
| [5.2.19](https://docs.djangoproject.com/en/5.2/releases/5.2.19/) | Multipart handling is relevant to existing imports and attachments. Scoped cache/transport should be distinguished from HTTP response caching. No application GeoDjango call site was identified. |
| [5.2.20](https://docs.djangoproject.com/en/5.2/releases/5.2.20/) | Review Django admin changelist and ORM lookup compatibility. No TMP use of `truncatechars_html` or Django response-cache middleware/decorators was found. Explicit `build_absolute_uri` calls used for portal/email links take a supplied location and are outside the no-location change. |
