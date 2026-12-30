#!/bin/bash
# =============================================================================
# JUST1KBOT - Консоль управления и администрирования
# =============================================================================
#
# Использование:
#   just1kbot               - Открыть интерактивное меню
#   just1kbot status        - Проверить статус всех сервисов
#   just1kbot version       - Показать версию и git-коммит
#   just1kbot logs [name]   - Просмотр логов (по умолчанию: bot)
#   just1kbot update        - Безопасное обновление (бэкап + git pull + rebuild)
#   just1kbot backup        - Создать резервную копию базы данных
#   just1kbot restore [f]   - Восстановить базу данных из бэкапа
#   just1kbot restart [srv] - Перезапустить бота или указанный сервис
#   just1kbot start         - Запустить все контейнеры
#   just1kbot stop          - Остановить сервисы
#   just1kbot doctor        - Диагностика сети, SSL, портов и Telegram API
#   just1kbot uninstall     - Полное безопасное удаление Just1kBot с сервера
#
# =============================================================================

set -euo pipefail

# Определение рабочей директории проекта
PROJECT_DIR="${PROJECT_DIR:-}"

# 1. Проверяем переменную окружения JUST1KBOT_DIR или PROJECT_DIR
if [[ -n "${JUST1KBOT_DIR:-}" ]] && [[ -f "${JUST1KBOT_DIR}/docker-compose.yml" ]]; then
    PROJECT_DIR="${JUST1KBOT_DIR}"
elif [[ -n "${PROJECT_DIR:-}" ]] && [[ -f "${PROJECT_DIR}/docker-compose.yml" ]]; then
    PROJECT_DIR="${PROJECT_DIR}"
else
    PROJECT_DIR=""
fi

# 2. Если не найдено, определяем реальный путь к скрипту с раскрытием всех симлинков
if [[ -z "$PROJECT_DIR" ]]; then
    SOURCE="${BASH_SOURCE[0]:-$0}"
    max_links=20
    while [ -h "$SOURCE" ] && [ "$max_links" -gt 0 ]; do
        DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
        SOURCE="$(readlink "$SOURCE")"
        [[ $SOURCE != /* ]] && SOURCE="$DIR/$SOURCE"
        ((max_links--))
    done
    SCRIPT_DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"

    if [[ -f "${SCRIPT_DIR}/../docker-compose.yml" ]]; then
        PROJECT_DIR="$(cd -P "${SCRIPT_DIR}/.." && pwd)"
    elif [[ -f "${SCRIPT_DIR}/docker-compose.yml" ]]; then
        PROJECT_DIR="${SCRIPT_DIR}"
    fi
fi

# 3. Если все еще не найдено, проверяем стандартные директории установки
if [[ -z "$PROJECT_DIR" ]]; then
    for candidate in /opt/just1kbot /root/just1kbot /home/*/just1kbot /var/www/just1kbot "$(pwd)"; do
        if [[ -d "$candidate" ]] && [[ -f "${candidate}/docker-compose.yml" ]]; then
            PROJECT_DIR="$(cd -P "$candidate" && pwd)"
            break
        fi
    done
fi

if [[ -z "$PROJECT_DIR" ]] || [[ ! -f "${PROJECT_DIR}/docker-compose.yml" ]]; then
    echo -e "\033[0;31m[✗] Ошибка: Не удалось найти проект Just1kBot (отсутствует docker-compose.yml в ${PROJECT_DIR:-$(pwd)}).\033[0m" >&2
    echo -e "\033[0;33m[!] Убедитесь, что проект установлен в /opt/just1kbot, /root/just1kbot или задайте переменную JUST1KBOT_DIR=/путь/к/проекту\033[0m" >&2
    exit 1
fi

cd "$PROJECT_DIR"

# Цветовая палитра
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

log() {
    echo -e "${GREEN}[+]${NC} $1"
}

warn() {
    printf '%b[!]%b %s\n' "${YELLOW}" "${NC}" "$1"
}

error() {
    echo -e "${RED}[✗]${NC} $1"
}

info() {
    echo -e "${CYAN}[i]${NC} $1"
}

run_privileged() {
    if [[ -n "${JUST1KBOT_NO_SUDO:-}" ]] || [[ ${EUID:-$(id -u)} -eq 0 ]]; then
        "$@"
    elif command -v sudo >/dev/null 2>&1; then
        sudo env "PATH=$PATH" "$@"
    else
        "$@"
    fi
}

print_ai_diagnostic_report() {
    local component="$1"
    local issue="$2"
    local action="$3"
    local error_details="$4"
    local resolution="$5"

    echo "" >&2
    echo -e "${RED}════════════════════════════════════════════════════════════════════════════════${NC}" >&2
    echo -e "${BOLD}${RED}🚨 JUST1KBOT INFRASTRUCTURE DIAGNOSTIC REPORT (AI-FRIENDLY)${NC}" >&2
    echo -e "${RED}════════════════════════════════════════════════════════════════════════════════${NC}" >&2
    echo -e "${BOLD}Компонент:${NC}          $component" >&2
    echo -e "${BOLD}Обнаруженная проблема:${NC} $issue" >&2
    echo -e "${BOLD}Действие:${NC}            $action" >&2
    echo -e "${BOLD}Детали ошибки:${NC}" >&2
    echo "$error_details" | sed 's/^/    /' >&2
    echo -e "${BOLD}Решение (скопируйте этот блок для отправки AI):${NC}" >&2
    echo "$resolution" | sed 's/^/    /' >&2
    echo -e "${RED}════════════════════════════════════════════════════════════════════════════════${NC}" >&2
    echo "" >&2
}



get_env_var() {
    local key="$1"
    local default_val="${2:-}"
    local env_file="${PROJECT_DIR}/.env"
    if [[ -f "$env_file" ]]; then
        local raw_val
        raw_val=$(grep -E "^${key}=" "$env_file" 2>/dev/null | head -n1 | cut -d'=' -f2- || echo "")
        if [[ -n "$raw_val" ]]; then
            raw_val="${raw_val%$'\r'}"
            raw_val="$(echo "$raw_val" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
            if [[ "$raw_val" =~ ^\"(.*)\"$ ]]; then
                raw_val="${BASH_REMATCH[1]}"
            elif [[ "$raw_val" =~ ^\'(.*)\'$ ]]; then
                raw_val="${BASH_REMATCH[1]}"
            fi
            echo "$raw_val"
            return 0
        fi
    fi
    echo "$default_val"
}


set_env_var() {
    local key="$1"
    local val="$2"
    local env_file="${PROJECT_DIR}/.env"
    [[ ! -f "$env_file" ]] && return 1

    local py_bin=""
    if command -v python3 >/dev/null 2>&1; then
        py_bin="python3"
    elif command -v python >/dev/null 2>&1; then
        py_bin="python"
    fi
    [[ -n "$py_bin" ]] || return 1

    "$py_bin" - "$env_file" "$key" "$val" <<'PYEOF'
import os
import sys

path, key, val = sys.argv[1:4]
with open(path, "r", encoding="utf-8", errors="replace") as f:
    lines = f.read().splitlines(keepends=True)

new_line = f"{key}={val}\n"
prefix = f"{key}="
found = False
out = []
for line in lines:
    if line.startswith(prefix):
        out.append(new_line)
        found = True
    else:
        out.append(line)
if not found:
    if out and not out[-1].endswith("\n"):
        out[-1] = out[-1] + "\n"
    out.append(new_line)

tmp_path = f"{path}.tmp.{os.getpid()}"
with open(tmp_path, "w", encoding="utf-8") as f:
    f.writelines(out)
os.chmod(tmp_path, 0o600)
os.replace(tmp_path, path)
PYEOF
}

# --- Версия панели и проверка обновлений ---
# Источник версии бота: pyproject.toml; коммит: git HEAD в PROJECT_DIR.
get_bot_version() {
    local ver=""
    if [[ -f "${PROJECT_DIR}/pyproject.toml" ]]; then
        ver=$(grep -E '^version = "' "${PROJECT_DIR}/pyproject.toml" 2>/dev/null | head -n1 | cut -d'"' -f2 || echo "")
    fi
    [[ -z "$ver" ]] && ver="unknown"
    echo "$ver"
}

get_bot_commit() {
    git -C "$PROJECT_DIR" rev-parse --short HEAD 2>/dev/null || echo "n/a"
}

bot_version_label() {
    local ver commit
    ver="$(get_bot_version)"
    commit="$(get_bot_commit)"
    if [[ "$commit" == "n/a" ]]; then
        echo "v${ver}"
    else
        echo "v${ver} (${commit})"
    fi
}

# Best-effort проверка новой версии при входе в меню. Строго read-only:
# опрашивает origin/main через git ls-remote, не меняет .git (нет fetch),
# не вызывает cmd_update, не расходует rate-limit GitHub REST API.
# Уведомляет только когда remote SHA отличается от локального HEAD;
# при совпадении SHA или ошибках (нет сети/timeout) молча пропускается (fail-safe).
check_bot_update_on_entry() {
    command -v git >/dev/null 2>&1 || return 0
    command -v timeout >/dev/null 2>&1 || return 0
    git -C "$PROJECT_DIR" rev-parse --git-dir >/dev/null 2>&1 || return 0

    local origin_url branch local_sha remote_sha
    origin_url=$(git -C "$PROJECT_DIR" remote get-url origin 2>/dev/null || echo "")
    [[ -n "$origin_url" ]] || return 0

    local env_branch=""
    if [[ -f "${PROJECT_DIR}/.env" ]]; then
        env_branch=$(grep -E '^JUST1KBOT_BRANCH=' "${PROJECT_DIR}/.env" | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" | tr -d '[:space:]' || true)
    fi
    branch=$(git -C "$PROJECT_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "main")
    [[ "$branch" == "HEAD" || -z "$branch" ]] && branch="main"
    branch="${JUST1KBOT_BRANCH:-${env_branch:-$branch}}"
    local_sha=$(git -C "$PROJECT_DIR" rev-parse HEAD 2>/dev/null || echo "")
    [[ "$local_sha" =~ ^[0-9a-f]{40}$ ]] || return 0

    # 100% read-only сетевой запрос к git-серверу (без лимитов API, без изменения .git)
    remote_sha=$(timeout 5s git -C "$PROJECT_DIR" ls-remote origin "refs/heads/${branch}" 2>/dev/null | awk '{print $1}' || true)

    if [[ "$remote_sha" =~ ^[0-9a-f]{40}$ ]] && [[ "$remote_sha" != "$local_sha" ]]; then
        echo -e "  ${YELLOW}⚠️  Доступны изменения в GitHub origin/${branch}. Выполните: [3] Безопасное обновление${NC}"
    fi
    return 0
}

sync_trusted_proxies_env() {
    local env_file="${PROJECT_DIR}/.env"
    [[ -f "$env_file" ]] || return 0
    TRUSTED_PROXIES_ENV_CHANGED=0

    local db_running="false"
    if docker inspect --format='{{.State.Running}}' just1kbot_db 2>/dev/null | grep -q "^true$"; then
        db_running="true"
    fi
    [[ "$db_running" == "true" ]] || return 0

    local api_urls inactive_urls psql_rc=0
    api_urls="$(docker exec just1kbot_db sh -c 'psql -U "${POSTGRES_USER:-just1kbot}" -d "${POSTGRES_DB:-just1kbot_bot}" -Atc "SELECT api_url FROM servers WHERE is_active = true AND lifecycle_status IN ('\''ACTIVE'\'', '\''DECOMMISSIONING'\'') AND (role = '\''ru_hub'\'' OR capabilities @> '\''[\"ru_hub\"]'\''::jsonb) ORDER BY id;"' 2>/dev/null)" || psql_rc=$?
    [[ $psql_rc -eq 0 ]] || return 0
    inactive_urls="$(docker exec just1kbot_db sh -c 'psql -U "${POSTGRES_USER:-just1kbot}" -d "${POSTGRES_DB:-just1kbot_bot}" -Atc "SELECT api_url FROM servers WHERE (is_active = false OR lifecycle_status NOT IN ('\''ACTIVE'\'', '\''DECOMMISSIONING'\'')) AND (role = '\''ru_hub'\'' OR capabilities @> '\''[\"ru_hub\"]'\''::jsonb) ORDER BY id;"' 2>/dev/null || true)"

    local py_bin=""
    if command -v python3 >/dev/null 2>&1; then
        py_bin="python3"
    elif command -v python >/dev/null 2>&1; then
        py_bin="python"
    fi
    [[ -n "$py_bin" ]] || return 0

    local cur_caddy resolved_caddy
    cur_caddy="$(get_env_var "CADDY_TRUSTED_PROXIES" "")"

    resolved_caddy="$("$py_bin" - "$api_urls" "$inactive_urls" "$cur_caddy" <<'PYEOF'
import ipaddress
import socket
import sys
from urllib.parse import urlsplit

socket.setdefaulttimeout(3.0)
urls_raw, inactive_raw, cur_caddy = sys.argv[1:4]
url_lines = [line.strip() for line in urls_raw.splitlines() if line.strip()]
inactive_lines = [line.strip() for line in inactive_raw.splitlines() if line.strip()]

def resolve_urls(lines):
    out = []
    seen = set()
    for u in lines:
        host = urlsplit(u).hostname
        if not host:
            continue
        try:
            ip_str = str(ipaddress.ip_address(host))
            if ip_str not in seen:
                seen.add(ip_str)
                out.append(ip_str)
            continue
        except ValueError:
            pass
        try:
            for info in socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM):
                addr = info[4][0] if info and len(info) >= 5 and info[4] else ""
                if not addr:
                    continue
                try:
                    ip_str = str(ipaddress.ip_address(addr))
                    if ip_str not in seen:
                        seen.add(ip_str)
                        out.append(ip_str)
                except ValueError:
                    continue
        except Exception:
            continue
    return out

hub_ips = resolve_urls(url_lines)
inactive_ips = set(resolve_urls(inactive_lines)) - set(hub_ips)

if url_lines and not hub_ips:
    print("")
    sys.exit(0)

def _is_valid_proxy_token(val):
    if val == "private_ranges":
        return True
    try:
        ipaddress.ip_network(val, strict=False)
        return True
    except ValueError:
        return False

def merge_tokens(existing_raw, base_tokens, sep):
    tokens = []
    token_set = set()
    raw_items = existing_raw.replace(",", " ").split() if existing_raw else []
    preserved = [
        item.strip()
        for item in raw_items
        if item.strip() and _is_valid_proxy_token(item.strip()) and item.strip() not in inactive_ips
    ]
    for item in list(base_tokens) + preserved + hub_ips:
        val = item.strip()
        if val and val not in token_set:
            token_set.add(val)
            tokens.append(val)
    return sep.join(tokens)

print(merge_tokens(cur_caddy, ["private_ranges"], " "))
PYEOF
)" || return 0

    if [[ -n "$resolved_caddy" && "$resolved_caddy" != "$cur_caddy" ]]; then
        set_env_var "CADDY_TRUSTED_PROXIES" "'${resolved_caddy}'"
        TRUSTED_PROXIES_ENV_CHANGED=1
    fi
    return 0
}

ensure_subscription_domains_caddy() {
    sync_trusted_proxies_env || true
    local env_file="${PROJECT_DIR}/.env"
    local conf_dir="${PROJECT_DIR}/caddy_conf.d"
    local sub_caddy="${conf_dir}/subscriptions.caddy"
    [[ -f "$env_file" ]] || return 0
    mkdir -p "$conf_dir"

    local main_dom sub_dom backup_dom cdn_dom app_port wi_prefix
    main_dom=$(grep -E '^DOMAIN=' "$env_file" | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" | tr -d '[:space:]' || true)
    sub_dom=$(grep -E '^SUBSCRIPTION_DOMAIN=' "$env_file" | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" | tr -d '[:space:]' || true)
    backup_dom=$(grep -E '^SUBSCRIPTION_BACKUP_DOMAIN=' "$env_file" | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" | tr -d '[:space:]' || true)
    cdn_dom=$(grep -E '^WHITE_INTERNET_CDN_DOMAIN=' "$env_file" | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" | tr -d '[:space:]' || true)
    app_port=$(grep -E '^YOOKASSA_WEBHOOK_PORT=' "$env_file" | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" | tr -d '[:space:]' || true)
    wi_prefix=$(grep -E '^WHITE_INTERNET_SUB_PATH_PREFIX=' "$env_file" | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" | tr -d '[:space:]' || true)
    app_port="${app_port:-8443}"
    wi_prefix="${wi_prefix:-/sub/wl}"

    local extra_hosts=()
    if [[ -n "$sub_dom" && "$sub_dom" != "$main_dom" && "$sub_dom" != "$cdn_dom" ]]; then
        extra_hosts+=("$sub_dom")
    fi
    if [[ -n "$backup_dom" && "$backup_dom" != "$main_dom" && "$backup_dom" != "$cdn_dom" && "$backup_dom" != "$sub_dom" ]]; then
        extra_hosts+=("$backup_dom")
    fi

    if [[ ${#extra_hosts[@]} -eq 0 ]]; then
        rm -f "$sub_caddy"
        return 0
    fi

    {
        for h in "${extra_hosts[@]}"; do
            cat <<EOF
${h} {
	encode zstd gzip
	header {
		Strict-Transport-Security "max-age=31536000; includeSubDomains"
		X-Content-Type-Options "nosniff"
		Referrer-Policy "no-referrer"
		X-Robots-Tag "noindex, nofollow, noarchive"
		-Server
		-Via
		-Alt-Svc
	}
	@sub path /sub* ${wi_prefix}*
	handle @sub {
		header X-Frame-Options "DENY"
		log_skip
		reverse_proxy bot:8080 {
			header_up X-Real-IP {client_ip}
			header_down -Server
			header_down -Via
		}
	}
	handle {
		respond 404
	}
}

EOF
        done
    } > "$sub_caddy"
}

ensure_status_ingress_network() {
    local status_caddy="${PROJECT_DIR}/caddy_conf.d/status.caddy"
    if [[ ! -f "$status_caddy" ]]; then
        return 0
    fi

    local project_basename
    project_basename=$(basename "$PROJECT_DIR" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')
    local target_net=""
    local candidate_nets=(
        "${COMPOSE_PROJECT_NAME:-${project_basename}}_status_net"
        "${project_basename}_status_net"
        "just1kbot_status_net"
    )
    for net in "${candidate_nets[@]}"; do
        if docker network inspect "$net" >/dev/null 2>&1; then
            target_net="$net"
            break
        fi
    done

    if [[ -z "$target_net" ]]; then
        return 0
    fi

    local kuma_cid
    kuma_cid=$(docker ps -q -f name=^uptime-kuma$ 2>/dev/null | head -n 1 || true)
    if [[ -n "$kuma_cid" ]]; then
        if ! docker network inspect "$target_net" --format '{{range .Containers}}{{.Name}} {{end}}' 2>/dev/null | grep -qw "uptime-kuma"; then
            info "Подключение Uptime Kuma к изолированной сети ${target_net}..."
            docker network connect "$target_net" "$kuma_cid" 2>/dev/null || true
        fi
    fi
}

disconnect_status_ingress_network() {
    local project_basename
    project_basename=$(basename "$PROJECT_DIR" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')
    local net ep
    for net in "${COMPOSE_PROJECT_NAME:-${project_basename}}_status_net" "${project_basename}_status_net" "just1kbot_status_net"; do
        if docker network inspect "$net" >/dev/null 2>&1; then
            for ep in $(docker network inspect "$net" --format '{{range .Containers}}{{.Name}} {{end}}' 2>/dev/null || true); do
                docker network disconnect -f "$net" "$ep" 2>/dev/null || true
            done
        fi
    done
}

dc_up() {
    docker compose up -d "$@"
    ensure_status_ingress_network
}


# --- 1. Статус системы ---
cmd_status() {
    echo -e "\n${BOLD}${BLUE}=== 📊 СТАТУС СЕРВИСОВ JUST1KBOT ===${NC}\n"
    info "Версия: $(bot_version_label)"
    echo ""
    docker compose ps

    echo -e "\n${BOLD}${BLUE}=== 💻 ИСПОЛЬЗОВАНИЕ РЕСУРСОВ ===${NC}\n"
    docker stats --no-stream --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.NetIO}}" | grep -E "NAME|just1kbot" || true

    mkdir -p backups
    local backup_count
    backup_count=$(find backups/ -maxdepth 1 -name "*.sql.gz.age" 2>/dev/null | wc -l | tr -d '[:space:]')
    if [[ "$backup_count" =~ ^[0-9]+$ ]] && [ "$backup_count" -gt 0 ]; then
        log "Найдено активных бэкапов: ${BOLD}${backup_count}${NC}"
        # shellcheck disable=SC2012
        ls -lh backups/*.sql.gz.age 2>/dev/null | tail -5 | awk '{print "   • " $9 " (" $5 ", " $6 " " $7 " " $8 ")"}'
    else
        warn "Локальных бэкапов в папке ./backups/ пока нет."
    fi
    echo ""
}

# --- 2. Просмотр логов ---
cmd_logs() {
    local service="${1:-bot}"
    echo -e "\n${BOLD}${BLUE}=== 📜 ЛОГИ СЕРВИСА: ${service} (Ctrl+C для выхода) ===${NC}\n"

    # Запуск логов в subshell для перехвата SIGINT без прерывания скрипта
    (
        trap 'echo ""' INT
        if [[ "$service" == "all" ]]; then
            docker compose logs -f --tail=100 || true
        else
            docker compose logs -f --tail=100 "$service" || true
        fi
    )
}

# --- 2.5. Предварительная проверка конфигурации (Pre-flight Check) ---
cmd_preflight() {
    echo -e "\n${BOLD}${BLUE}=== 🔍 ПРЕДВАРИТЕЛЬНАЯ ПРОВЕРКА (PRE-FLIGHT CHECK) ===${NC}\n"
    local has_errors=false

    # 1. Проверка наличия .env
    if [[ ! -f "${PROJECT_DIR}/.env" ]]; then
        error "Файл конфигурации ${PROJECT_DIR}/.env не найден!"
        return 1
    fi

    # 2. Проверка прав .env (строго 600)
    local env_perms
    env_perms=$(stat -c "%a" "${PROJECT_DIR}/.env" 2>/dev/null || stat -f "%Lp" "${PROJECT_DIR}/.env" 2>/dev/null || echo "")
    if [[ "$env_perms" != "600" ]]; then
        warn "Файл .env имеет права ($env_perms). Устанавливаем строго 600: chmod 600 ${PROJECT_DIR}/.env"
        if ! chmod 600 "${PROJECT_DIR}/.env" 2>/dev/null; then
            error "Не удалось применить chmod 600 к ${PROJECT_DIR}/.env!"
            has_errors=true
        else
            env_perms=$(stat -c "%a" "${PROJECT_DIR}/.env" 2>/dev/null || stat -f "%Lp" "${PROJECT_DIR}/.env" 2>/dev/null || echo "")
            if [[ "$env_perms" != "600" ]]; then
                error "Права файла ${PROJECT_DIR}/.env ($env_perms) не равны 600!"
                has_errors=true
            fi
        fi
    fi

    # 2.1. Проверка отсутствия дублирующихся переменных в .env
    local duplicate_keys
    duplicate_keys=$(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "${PROJECT_DIR}/.env" 2>/dev/null | cut -d'=' -f1 | sort | uniq -d | tr '\n' ' ' || true)
    if [[ -n "${duplicate_keys// }" ]]; then
        error "Обнаружены дублирующиеся переменные в .env: $duplicate_keys"
        has_errors=true
    fi

    # 3. Обязательные переменные окружения
    local req_vars=(BOT_TOKEN POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB DB_ENCRYPTION_KEY BACKUP_AGE_RECIPIENT SUPPORT_USERNAME YOOKASSA_SHOP_ID YOOKASSA_SECRET_KEY YOOKASSA_RETURN_URL DOMAIN SSL_EMAIL)
    for var_name in "${req_vars[@]}"; do
        local val
        val=$(grep -E "^${var_name}=" "${PROJECT_DIR}/.env" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || true)
        if [[ -z "$val" ]]; then
            error "В .env отсутствует или пуста обязательная переменная: $var_name"
            has_errors=true
        fi
    done

    # 3.1. Проверка идентификаторов администратора (ADMIN_IDS)
    local admin_raw
    admin_raw=$(grep -E "^ADMIN_IDS=" "${PROJECT_DIR}/.env" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"[]" || true)
    if [[ -z "$admin_raw" ]]; then
        error "В .env отсутствует обязательная переменная администратора: ADMIN_IDS='[123456789]'"
        has_errors=true
    else
        IFS=',' read -ra id_tokens <<< "$admin_raw"
        for token in "${id_tokens[@]}"; do
            token="$(echo "$token" | tr -d ' ')"
            if [[ -z "$token" ]] || [[ ! "$token" =~ ^[0-9]+$ ]] || [[ "$token" -le 0 ]]; then
                error "Некорректный ID администратора в .env: '$token'. Должен быть положительным целым числом (Telegram user ID)."
                has_errors=true
            fi
        done
    fi

    # 5. Проверка формата SSL_EMAIL (если задан)
    local ssl_email
    ssl_email=$(grep -E "^SSL_EMAIL=" "${PROJECT_DIR}/.env" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || true)
    if [[ -n "$ssl_email" ]] && [[ ! "$ssl_email" =~ ^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$ ]]; then
        error "Некорректный email для Let's Encrypt в SSL_EMAIL: '$ssl_email'"
        has_errors=true
    fi

    # 6. Проверка формата DOMAIN (если задан)
    local domain
    domain=$(grep -E "^DOMAIN=" "${PROJECT_DIR}/.env" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || true)
    if [[ -n "$domain" ]] && [[ "$domain" =~ ^https?:// ]]; then
        error "DOMAIN не должен содержать протокол 'http://' или 'https://' (укажите только имя хоста, например: vpn.example.com)"
        has_errors=true
    fi

    # 7. Проверка доступности Docker daemon и Docker Compose
    if ! command -v docker >/dev/null 2>&1; then
        error "Docker CLI не установлен в системе!"
        has_errors=true
    elif ! docker info >/dev/null 2>&1; then
        error "Docker daemon недоступен или служба Docker не запущена!"
        has_errors=true
    elif ! docker compose version >/dev/null 2>&1; then
        error "Docker Compose (v2) не установлен или недоступен!"
        has_errors=true
    fi

    # 8. Проверка свободного места на диске (минимум 500 МБ)
    local free_kb
    free_kb=$(df -kP "${PROJECT_DIR}" 2>/dev/null | awk 'NR==2 {print $4}' || echo "")
    if [[ "$free_kb" =~ ^[0-9]+$ ]] && (( free_kb < 512000 )); then
        error "Недостаточно свободного места на диске: $(( free_kb / 1024 )) МБ. Требуется минимум 500 МБ для безопасной сборки и создания бэкапов."
        has_errors=true
    fi

    # 9. Проверка портов 80 и 443 для веб-сервера Caddy (Fail-Closed)
    if grep -Eq '^[[:space:]]*USE_EXTERNAL_NGINX[[:space:]]*=[[:space:]]*["'\''"]?(true|1)["'\''"]?' "${PROJECT_DIR}/.env" 2>/dev/null; then
        error "Обнаружена устаревшая конфигурация USE_EXTERNAL_NGINX=true в .env! Поддержка внешнего Nginx в боте прекращена: веб-сервер Caddy теперь является единственным шлюзом. Удалите переменную из .env и освободите порты 80/443 для Caddy."
        has_errors=true
    fi

    local caddy_running
    caddy_running=$(docker inspect --format='{{.State.Status}}' just1kbot_caddy 2>/dev/null || echo "")
    if [[ "$caddy_running" != "running" ]]; then
        local port_conflict=""
        for p in 80 443; do
            local p_proc
            p_proc=$(run_privileged ss -tlnp 2>/dev/null | grep -E "[:\s]${p}[[:space:]]" || netstat -tlnp 2>/dev/null | grep -E "[:\s]${p}[[:space:]]" || true)
            if [[ -n "$p_proc" ]] && echo "$p_proc" | grep -qvE "docker|docker-proxy"; then
                port_conflict="${p}:Занят сторонним процессом хоста: ${p_proc}"
                break
            fi
        done
        if [[ -z "$port_conflict" ]] && command -v python3 >/dev/null 2>&1; then
            port_conflict=$(python3 -c "
import socket, errno

for p in [80, 443]:
    s_conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s_conn.settimeout(0.3)
    try:
        if s_conn.connect_ex(('127.0.0.1', p)) == 0:
            print(f'{p}:Port already in use by active listener on 127.0.0.1:{p}')
            break
    except Exception:
        pass
    finally:
        s_conn.close()

    s_bind = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s_bind.bind(('0.0.0.0', p))
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            print(f'{p}:Address already in use ({e})')
            break
    except Exception:
        pass
    finally:
        try:
            s_bind.close()
        except Exception:
            pass
" 2>/dev/null || echo "")
        fi

        if [[ -n "$port_conflict" ]]; then
            print_ai_diagnostic_report \
                "Ports 80/443" \
                "Порт для Caddy недоступен ($port_conflict)" \
                "Проверка привязки портов 80 и 443" \
                "Порт занят другим процессом на хосте." \
                "1. Проверьте занятость портов: sudo ss -tulpn | grep -E ':80|:443'\n2. Освободите или остановите конфликтующий процесс перед запуском."
            has_errors=true
        fi
    fi

    if [ "$has_errors" = "true" ]; then
        error "Предварительная проверка окружения завершилась с ошибками. Исправьте конфигурацию перед продолжением."
        return 1
    fi

    log "Предварительная проверка базового окружения (preflight) успешно пройдена."
    return 0
}

_rollback_services_after_db_failure() {
    local rollback_commit="$1"
    local pre_update_backup="${2:-}"

    if [[ -z "$rollback_commit" ]]; then
        return 0
    fi

    warn "🚨 Выполняем откат исходного кода к коммиту $rollback_commit..."
    git reset --hard "$rollback_commit" 2>/dev/null || true
    dc_up --build 2>/dev/null || true

    info "Проверка работоспособности сервисов старой версии..."
    local mig_timeout=60
    local mig_elapsed=0
    local mig_healthy=false

    while [ "$mig_elapsed" -lt "$mig_timeout" ]; do
        local m_db m_bot m_caddy
        m_db="$(docker inspect --format='{{.State.Health.Status}}' just1kbot_db 2>/dev/null || echo starting)"
        m_bot="$(docker inspect --format='{{.State.Health.Status}}' just1kbot_app 2>/dev/null || echo starting)"
        m_caddy="$(docker inspect --format='{{.State.Status}}' just1kbot_caddy 2>/dev/null || echo starting)"

        local m_caddy_ok=false
        if [ "$m_caddy" = "running" ]; then
            m_caddy_ok=true
        fi

        if [ "$m_db" = "healthy" ] && [ "$m_bot" = "healthy" ] && [ "$m_caddy_ok" = "true" ]; then
            mig_healthy=true
            break
        fi
        printf "."
        sleep 2
        mig_elapsed=$((mig_elapsed + 2))
    done
    echo ""

    if [ "$mig_healthy" = "true" ]; then
        log "Старая версия сервисов восстановлена и работает в штатном режиме."
    else
        error "КРИТИЧЕСКАЯ ОШИБКА: Старая версия сервисов не смогла запуститься (возможно, из-за частично применённых миграций)!"
        if [[ -n "$pre_update_backup" ]] && [[ -f "$pre_update_backup" ]]; then
            warn "Для полного восстановления базы данных к исходному состоянию перед обновлением выполните:"
            echo -e "${BOLD}${YELLOW}    just1kbot restore $pre_update_backup${NC}"
        else
            warn "Для полного восстановления рабочей базы данных выполните: just1kbot restore"
        fi
        docker compose logs --tail=50 bot
    fi
}

# --- Настройка системных параметров ядра (ICMP Stealth + IPv6 Leak Protection) ---
apply_sysctl_hardening() {
    local sysctl_file="${JUST1KBOT_SYSCTL_D_CONF:-/etc/sysctl.d/99-just1kbot.conf}"
    local needs_update=0
    if [[ ! -f "$sysctl_file" ]]; then
        needs_update=1
    elif ! grep -Eq '^[[:space:]]*net\.ipv4\.icmp_echo_ignore_all[[:space:]]*=[[:space:]]*1' "$sysctl_file" 2>/dev/null || \
         ! grep -Eq '^[[:space:]]*net\.ipv6\.conf\.all\.disable_ipv6[[:space:]]*=[[:space:]]*1' "$sysctl_file" 2>/dev/null || \
         ! grep -Eq '^[[:space:]]*net\.ipv6\.conf\.default\.disable_ipv6[[:space:]]*=[[:space:]]*1' "$sysctl_file" 2>/dev/null || \
         ! grep -Eq '^[[:space:]]*net\.ipv6\.conf\.lo\.disable_ipv6[[:space:]]*=[[:space:]]*1' "$sysctl_file" 2>/dev/null; then
        needs_update=1
    fi

    if [[ $needs_update -eq 1 ]]; then
        local tmp_sysctl
        tmp_sysctl="$(mktemp /tmp/sysctl_just1k.XXXXXX 2>/dev/null)" || {
            warn "Не удалось создать временный файл для применения параметров sysctl."
            return 1
        }
        if [[ -f "$sysctl_file" ]]; then
            cat "$sysctl_file" > "$tmp_sysctl" 2>/dev/null || true
            if grep -Eq '^[[:space:]]*net\.ipv4\.icmp_echo_ignore_all[[:space:]]*=' "$tmp_sysctl" 2>/dev/null; then
                sed -i -E '/^[[:space:]]*net\.ipv4\.icmp_echo_ignore_all[[:space:]]*=/d' "$tmp_sysctl" 2>/dev/null || true
            fi
            if grep -Eq '^[[:space:]]*net\.ipv6\.conf\.(all|default|lo)\.disable_ipv6[[:space:]]*=' "$tmp_sysctl" 2>/dev/null; then
                sed -i -E '/^[[:space:]]*net\.ipv6\.conf\.(all|default|lo)\.disable_ipv6[[:space:]]*=/d' "$tmp_sysctl" 2>/dev/null || true
            fi
        fi
        echo "net.ipv4.icmp_echo_ignore_all = 1" >> "$tmp_sysctl"
        echo "net.ipv6.conf.all.disable_ipv6 = 1" >> "$tmp_sysctl"
        echo "net.ipv6.conf.default.disable_ipv6 = 1" >> "$tmp_sysctl"
        echo "net.ipv6.conf.lo.disable_ipv6 = 1" >> "$tmp_sysctl"
        run_privileged install -D -m 644 "$tmp_sysctl" "$sysctl_file" 2>/dev/null || true
        rm -f "$tmp_sysctl" 2>/dev/null || true
    fi

    local ufw_conf="${JUST1KBOT_UFW_SYSCTL_CONF:-/etc/ufw/sysctl.conf}"
    if [[ -f "$ufw_conf" ]]; then
        local tmp_ufw
        tmp_ufw="$(mktemp /tmp/ufw_sysctl_just1k.XXXXXX 2>/dev/null)" || true
        if [[ -n "$tmp_ufw" ]]; then
            if cp -a "$ufw_conf" "$tmp_ufw" 2>/dev/null || run_privileged cp -a "$ufw_conf" "$tmp_ufw" 2>/dev/null; then
                if grep -Eq '^[#[:space:]]*net/ipv4/icmp_echo_ignore_all[[:space:]]*=' "$tmp_ufw" 2>/dev/null; then
                    sed -i -E '/^[#[:space:]]*net\/ipv4\/icmp_echo_ignore_all[[:space:]]*=/d' "$tmp_ufw" 2>/dev/null || true
                fi
                echo "net/ipv4/icmp_echo_ignore_all=1" >> "$tmp_ufw"
                run_privileged cp "$tmp_ufw" "$ufw_conf" 2>/dev/null || true
                run_privileged chmod 644 "$ufw_conf" 2>/dev/null || true
            fi
            rm -f "$tmp_ufw" 2>/dev/null || true
        fi
    fi

    if command -v sysctl >/dev/null 2>&1; then
        run_privileged sysctl -w net.ipv4.icmp_echo_ignore_all=1 >/dev/null 2>&1 || true
        run_privileged sysctl -w net.ipv6.conf.all.disable_ipv6=1 >/dev/null 2>&1 || true
        run_privileged sysctl -w net.ipv6.conf.default.disable_ipv6=1 >/dev/null 2>&1 || true
        run_privileged sysctl -w net.ipv6.conf.lo.disable_ipv6=1 >/dev/null 2>&1 || true
        if [[ -f "$sysctl_file" ]]; then
            run_privileged sysctl -p "$sysctl_file" >/dev/null 2>&1 || true
        fi
    fi

    local icmp_curr
    icmp_curr="$(cat /proc/sys/net/ipv4/icmp_echo_ignore_all 2>/dev/null || echo "0")"
    if [[ "$icmp_curr" != "1" ]]; then
        warn "Параметр net.ipv4.icmp_echo_ignore_all не применился в ядре (проверьте права или ограничения контейнера)."
    fi
    local ipv6_curr
    ipv6_curr="$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null || echo "0")"
    if [[ "$ipv6_curr" != "1" ]]; then
        warn "Параметр net.ipv6.conf.all.disable_ipv6 не применился в ядре (проверьте права или ограничения контейнера)."
    fi
}

# --- 3. Безопасное обновление ---
cmd_update() {
    echo -e "\n${BOLD}${BLUE}=== 🔄 БЕЗОПАСНОЕ ОБНОВЛЕНИЕ JUST1KBOT ===${NC}\n"

    info "Шаг 1/6. Предварительная проверка конфигурации (Preflight Check)..."
    if ! cmd_preflight; then
        error "Обновление остановлено: предварительная проверка не пройдена."
        return 1
    fi

    # Проверка наличия локальных незакоммиченных изменений
    local did_stash=false
    local dirty_changes
    dirty_changes=$(git status --porcelain 2>/dev/null || true)
    if [[ -n "$dirty_changes" ]]; then
        warn "Обнаружены незакоммиченные локальные изменения:"
        git status -s
        echo ""
        local stash_confirm="n"
        if ! read -r -t 60 -p "Временно спрятать изменения (git stash) и продолжить обновление? (y/N): " stash_confirm; then
            echo ""
            stash_confirm="n"
        fi
        if [[ "$stash_confirm" =~ ^[Yy]$ ]]; then
            git stash -u
            did_stash=true
            log "Локальные изменения сохранены в git stash."
        else
            if [[ ! -t 0 ]]; then
                print_ai_diagnostic_report \
                    "Git Working Tree" \
                    "Обнаружены незакоммиченные локальные изменения в non-interactive режиме" \
                    "Обновление отменено для защиты пользовательских файлов (Fail-Closed)" \
                    "$(git status -s)" \
                    "1. Проверьте изменения: git status\n2. Сохраните их: git stash или закоммитьте: git commit -am 'local fixes'\n3. Повторите: just1kbot update"
                return 1
            fi
            info "Обновление отменено пользователем."
            return 0
        fi
    fi

    local env_branch=""
    if [[ -f "${PROJECT_DIR}/.env" ]]; then
        env_branch=$(grep -E '^JUST1KBOT_BRANCH=' "${PROJECT_DIR}/.env" | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" | tr -d '[:space:]' || true)
    fi
    local target_branch="${JUST1KBOT_BRANCH:-${env_branch:-}}"

    local current_branch
    current_branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "main")
    if [[ "$current_branch" == "HEAD" ]] || [[ -z "$current_branch" ]]; then
        local checkout_branch="${target_branch:-main}"
        warn "Обнаружено состояние detached HEAD. Переключаемся на ветку $checkout_branch..."
        if ! git checkout "$checkout_branch" 2>/dev/null; then
            error "Не удалось переключиться на ветку $checkout_branch из detached HEAD."
            return 1
        fi
        current_branch="$checkout_branch"
    elif [[ -n "$target_branch" && "$current_branch" != "$target_branch" ]]; then
        info "Переключаемся на целевую ветку $target_branch (задана в конфигурации)..."
        if ! git checkout "$target_branch" 2>/dev/null; then
            error "Не удалось переключиться на ветку $target_branch! Проверьте git status."
            return 1
        fi
        current_branch="$target_branch"
    fi

    local rollback_commit=""
    rollback_commit="$(git rev-parse HEAD 2>/dev/null || true)"
    local migrations_applied=false

    info "Шаг 2/6. Создание страховочного бэкапа базы данных..."
    LAST_BACKUP_FILE=""
    if ! cmd_backup || [[ -z "$LAST_BACKUP_FILE" ]] || [[ ! -f "$LAST_BACKUP_FILE" ]]; then
        error "Обновление остановлено: не удалось создать страховочный бэкап базы данных."
        return 1
    fi
    local pre_update_backup="$LAST_BACKUP_FILE"

    info "Шаг 3/6. Получение обновлений из Git (ветка: $current_branch)..."
    if ! git fetch origin "$current_branch"; then
        error "Обновление остановлено: не удалось связаться с origin/$current_branch."
        return 1
    fi

    local local_hash remote_hash base_hash
    local_hash=$(git rev-parse HEAD 2>/dev/null || true)
    remote_hash=$(git rev-parse "origin/$current_branch" 2>/dev/null || true)
    base_hash=$(git merge-base HEAD "origin/$current_branch" 2>/dev/null || true)

    if [[ "$local_hash" == "$remote_hash" ]]; then
        info "Установлена актуальная версия ($local_hash). Новых коммитов в origin/$current_branch нет."
        local force_rebuild="n"
        if ! read -r -t 60 -p "Пересобрать образы и перезапустить контейнеры без обновления кода? (y/N): " force_rebuild; then
            echo ""
            force_rebuild="n"
        fi
        if [[ ! "$force_rebuild" =~ ^[Yy]$ ]]; then
            apply_sysctl_hardening
            ensure_subscription_domains_caddy
            if [[ "${TRUSTED_PROXIES_ENV_CHANGED:-0}" == "1" ]]; then
                info "Обновлён список CADDY_TRUSTED_PROXIES — применяю переменные окружения в caddy..."
                if ! dc_up caddy; then
                    error "Не удалось пересоздать caddy для применения CADDY_TRUSTED_PROXIES!"
                    return 1
                fi
            elif docker inspect --format='{{.State.Status}}' just1kbot_caddy 2>/dev/null | grep -q "^running$"; then
                docker exec just1kbot_caddy caddy reload --config /etc/caddy/Caddyfile 2>/dev/null || true
            fi
            log "Обновление завершено (код уже актуален)."
            if [ "$did_stash" = "true" ]; then
                echo ""
                warn "⚠️ ВНИМАНИЕ: Ваши локальные изменения сохранены в git stash (stash@{0}) и НЕ были восстановлены автоматически."
                info "Для просмотра сохранённых изменений: git stash show -p"
                info "Для применения изменений: git stash pop"
            fi
            return 0
        fi
    elif [[ "$base_hash" == "$local_hash" ]]; then
        info "Обнаружены новые коммиты в origin/$current_branch. Выполняем безопасное обновление (fast-forward pull)..."
        if ! git pull --ff-only origin "$current_branch"; then
            error "Ошибка при выполнении git pull --ff-only!"
            return 1
        fi
    elif [[ "$base_hash" == "$remote_hash" ]]; then
        local ahead_count
        ahead_count=$(git rev-list --count "origin/$current_branch..HEAD" 2>/dev/null || echo "несколько")
        warn "Локальная ветка опережает origin/$current_branch на $ahead_count коммит(ов)."
        warn "Автоматическая перезапись отменена во избежание потери локальных коммитов или hotfix."
        echo ""
        local force_overwrite="n"
        if ! read -r -t 60 -p "Принудительно перезаписать локальные коммиты версией из origin/$current_branch? (y/N): " force_overwrite; then
            echo ""
            force_overwrite="n"
        fi
        if [[ "$force_overwrite" =~ ^[Yy]$ ]]; then
            local backup_branch
            backup_branch="backup-local-ahead-$(date +%Y%m%d_%H%M%S)"
            git branch "$backup_branch"
            log "Локальные коммиты сохранены в резервной ветке: $backup_branch"
            if ! git reset --hard "origin/$current_branch"; then
                error "Ошибка сброса ветки к origin/$current_branch!"
                return 1
            fi
        else
            if [[ ! -t 0 ]]; then
                print_ai_diagnostic_report \
                    "Git Synchronization" \
                    "Локальная ветка опережает origin/$current_branch на $ahead_count коммит(ов)" \
                    "Обновление отменено в non-interactive режиме для защиты локальных коммитов" \
                    "$(git log -n 3 --oneline "origin/$current_branch..HEAD" 2>/dev/null || true)" \
                    "1. Проверьте локальные коммиты: git log origin/$current_branch..HEAD\n2. Если хотите принудительно обновить: git branch backup-local && git reset --hard origin/$current_branch"
                return 1
            fi
            info "Обновление отменено пользователем."
            return 0
        fi
    else
        warn "Обнаружено расхождение истории коммитов между локальной версией и origin/$current_branch."
        echo ""
        local confirm_diverge="n"
        if ! read -r -t 60 -p "Создать резервную ветку и синхронизировать с origin/$current_branch? (y/N): " confirm_diverge; then
            echo ""
            confirm_diverge="n"
        fi
        if [[ "$confirm_diverge" =~ ^[Yy]$ ]]; then
            local backup_branch
            backup_branch="backup-diverged-$(date +%Y%m%d_%H%M%S)"
            git branch "$backup_branch"
            log "Локальная история сохранена в ветке $backup_branch"
            if ! git reset --hard "origin/$current_branch"; then
                error "Ошибка сброса ветки к origin/$current_branch!"
                return 1
            fi
        else
            if [[ ! -t 0 ]]; then
                print_ai_diagnostic_report \
                    "Git Synchronization" \
                    "История коммитов локальной ветки разошлась с origin/$current_branch (Diverged)" \
                    "Обновление отменено в non-interactive режиме во избежание потери данных" \
                    "Локальный HEAD: $local_hash, Remote: $remote_hash, Base: $base_hash" \
                    "1. Проверьте различия: git log --graph --oneline HEAD...origin/$current_branch\n2. Синхронизируйте ветку вручную: git reset --hard origin/$current_branch"
                return 1
            fi
            info "Обновление отменено пользователем."
            return 0
        fi
    fi

    PROJECT_DIR="$PROJECT_DIR" bash "${PROJECT_DIR}/scripts/cli.sh" _update-post "${rollback_commit:-}" "${pre_update_backup:-}" "${did_stash:-false}"
}

_warn_if_stashed() {
    local did_stash="${1:-false}"
    if [ "$did_stash" = "true" ]; then
        echo ""
        warn "⚠️ ВНИМАНИЕ: Ваши локальные изменения сохранены в git stash (stash@{0}) и НЕ были восстановлены автоматически."
        info "Для просмотра сохранённых изменений: git stash show -p"
        info "Для применения изменений поверх новой версии: git stash pop"
    fi
}

cmd_update_post() {
    local rollback_commit="${1:-}"
    local pre_update_backup="${2:-}"
    local did_stash="${3:-false}"
    local migrations_applied=false

    info "Шаг 4/6. Сборка образов, валидация конфигурации и применение миграций..."
    if ! docker compose build || ! docker compose --profile tools build backup; then
        error "Ошибка при сборке Docker-образов новой версии!"
        if [[ -n "$rollback_commit" ]]; then
            warn "🚨 Выполняем автоматический откат исходного кода к коммиту $rollback_commit..."
            git reset --hard "$rollback_commit"
        fi
        _warn_if_stashed "$did_stash"
        return 1
    fi

    info "Валидация конфигурации через Pydantic Settings в обновлённом образе..."
    local pydantic_err=""
    if ! pydantic_err=$(docker compose run --rm --no-deps bot python -c "from config.settings import get_settings; get_settings()" 2>&1); then
        error "Ошибка валидации конфигурации Pydantic Settings в новой версии кода!"
        echo "$pydantic_err" | tail -n 5 >&2
        if [[ -n "$rollback_commit" ]]; then
            warn "🚨 Отменяем обновление и возвращаем исходный код к коммиту $rollback_commit..."
            git reset --hard "$rollback_commit"
        fi
        _warn_if_stashed "$did_stash"
        return 1
    fi

    info "Остановка сервиса бота перед миграциями (Cold Deploy)..."
    if ! docker compose stop bot; then
        error "Ошибка при остановке сервиса бота перед миграциями (Cold Deploy)! Развёртывание прервано."
        if [[ -n "$rollback_commit" ]]; then
            warn "🚨 Отменяем обновление и возвращаем исходный код к коммиту $rollback_commit..."
            git reset --hard "$rollback_commit"
            dc_up
        fi
        _warn_if_stashed "$did_stash"
        return 1
    fi

    local alembic_before="" alembic_after=""
    local pg_user pg_db
    pg_user="$(get_env_var "POSTGRES_USER" "just1kbot")"
    pg_db="$(get_env_var "POSTGRES_DB" "just1kbot_bot")"
    alembic_before="$(docker compose exec -T db psql -U "$pg_user" -d "$pg_db" -Atc "SELECT version_num FROM alembic_version ORDER BY version_num;" 2>/dev/null || true)"

    info "Применение миграций базы данных..."
    if ! docker compose run --rm migrate; then
        error "Ошибка при применении миграций базы данных! Запуск новых контейнеров отменён."
        alembic_after="$(docker compose exec -T db psql -U "$pg_user" -d "$pg_db" -Atc "SELECT version_num FROM alembic_version ORDER BY version_num;" 2>/dev/null || true)"
        if [[ -n "$alembic_before" ]] && [[ "$alembic_before" == "$alembic_after" ]]; then
            _rollback_services_after_db_failure "$rollback_commit" "$pre_update_backup"
        else
            warn "Схема БД могла измениться во время миграции (before='${alembic_before}', after='${alembic_after}') — автоматический откат кода пропущен."
            if [ -n "${pre_update_backup:-}" ]; then
                warn "Проверьте состояние БД и при необходимости выполните: just1kbot restore $pre_update_backup"
            fi
        fi
        _warn_if_stashed "$did_stash"
        return 1
    fi
    alembic_after="$(docker compose exec -T db psql -U "$pg_user" -d "$pg_db" -Atc "SELECT version_num FROM alembic_version ORDER BY version_num;" 2>/dev/null || true)"
    if [[ -n "$alembic_before" ]] && [[ "$alembic_before" == "$alembic_after" ]]; then
        migrations_applied=false
    else
        migrations_applied=true
    fi

    info "Проверка инвариантов базы данных (Invariant Integrity Audit)..."
    local db_ready=false
    local db_wait=0
    while [ "$db_wait" -lt 30 ]; do
        local cur_db_h
        cur_db_h="$(docker inspect --format='{{.State.Health.Status}}' just1kbot_db 2>/dev/null || echo starting)"
        if [ "$cur_db_h" = "healthy" ]; then
            db_ready=true
            break
        fi
        sleep 2
        db_wait=$((db_wait + 2))
    done

    if [ "$db_ready" != "true" ]; then
        error "База данных (just1kbot_db) не находится в состоянии healthy! Проверка инвариантов отменена."
        if [[ "$migrations_applied" != "true" ]]; then
            _rollback_services_after_db_failure "$rollback_commit" "$pre_update_backup"
        else
            warn "Миграции базы данных уже применены — автоматический откат кода не выполняется, чтобы не запустить старый код на новой схеме."
            if [ -n "${pre_update_backup:-}" ]; then
                warn "Восстановите БД из резервной копии: just1kbot restore \"$pre_update_backup\" и затем откатите код."
            fi
        fi
        return 1
    fi

    if ! docker compose run --rm --no-deps bot python scripts/audit_invariants.py; then
        error "Нарушение инвариантов базы данных после применения миграций! Развёртывание прервано."
        if [ "${migrations_applied:-false}" = "true" ]; then
            warn "Миграции базы данных уже применены — автоматический откат кода не выполняется, чтобы не запустить старый код на новой схеме."
            if [ -n "${pre_update_backup:-}" ]; then
                warn "Восстановите БД из резервной копии: just1kbot restore \"$pre_update_backup\" и затем откатите код."
            fi
        else
            _rollback_services_after_db_failure "$rollback_commit" "$pre_update_backup"
        fi
        return 1
    fi

    # `compose up` never applies new network opts (e.g. MTU) to existing
    # networks — only a recreate does. Detect compose network changes in the
    # pulled update and recreate networks (named volumes survive plain down).
    local need_network_recreate="false"
    if git diff --name-only "$rollback_commit"..HEAD -- docker-compose.yml 2>/dev/null | grep -q .; then
        if git diff "$rollback_commit"..HEAD -- docker-compose.yml 2>/dev/null | grep -Eq '^[+-](networks:|.*(driver_opts|mtu))'; then
            need_network_recreate="true"
        fi
    fi

    # Single-file bind mount (./Caddyfile:/etc/caddy/Caddyfile:ro) keeps pointing
    # to the old inode after `git pull` replaces Caddyfile. Detect both git diff
    # and host-vs-container inode mismatch, validate before recreating, and guard
    # recreate so Step 6 diagnostics still run on error.
    local need_caddy_recreate="false"
    if [[ -n "$rollback_commit" ]] && git diff --name-only "$rollback_commit"..HEAD -- Caddyfile 2>/dev/null | grep -q .; then
        need_caddy_recreate="true"
    fi
    if [[ "$need_caddy_recreate" != "true" ]] && [[ -f Caddyfile ]]; then
        local host_caddy_inode=""
        local ctr_caddy_inode=""
        host_caddy_inode="$(stat -c '%i' Caddyfile 2>/dev/null || true)"
        ctr_caddy_inode="$(docker exec just1kbot_caddy stat -c '%i' /etc/caddy/Caddyfile 2>/dev/null || true)"
        if [[ -n "$host_caddy_inode" ]] && [[ -n "$ctr_caddy_inode" ]] && [[ "$host_caddy_inode" != "$ctr_caddy_inode" ]]; then
            need_caddy_recreate="true"
        fi
    fi

    info "Шаг 5/6. Запуск обновлённых сервисов..."
    ensure_subscription_domains_caddy
    local caddy_valid=true
    if [[ "$need_caddy_recreate" == "true" ]]; then
        local caddy_val_out=""
        if ! caddy_val_out="$(docker compose run --rm --no-deps caddy caddy validate --config /etc/caddy/Caddyfile 2>&1)"; then
            caddy_valid=false
            warn "Валидация нового Caddyfile не прошла — пропускаю пересоздание caddy, чтобы сохранить текущий сервис."
            printf '%s\n' "$caddy_val_out"
        fi
    fi
    if [[ "$need_network_recreate" == "true" ]]; then
        warn "Обновление изменило параметры docker-сетей — пересоздаю сети (краткий даунтайм ~1 мин, данные в volumes сохраняются)..."
        disconnect_status_ingress_network
        docker compose down
        dc_up --remove-orphans
    elif [[ "$caddy_valid" != "true" ]]; then
        dc_up --remove-orphans db bot
    else
        dc_up --remove-orphans
        if [[ "$need_caddy_recreate" == "true" ]]; then
            info "Обновлён Caddyfile — пересоздаю контейнер caddy для подхвата нового inode..."
            dc_up --no-deps --force-recreate caddy || warn "Не удалось пересоздать контейнер caddy; продолжаю диагностику..."
        fi
    fi

    info "Шаг 6/6. Проверка статуса здоровья сервисов (Healthcheck)..."
    local timeout=120
    local elapsed=0
    local update_ok=false

    while [ "$elapsed" -lt "$timeout" ]; do
        local db_h
        local bot_h
        local caddy_s
        local migrate_s

        db_h="$(docker inspect --format='{{.State.Health.Status}}' just1kbot_db 2>/dev/null || echo starting)"
        bot_h="$(docker inspect --format='{{.State.Health.Status}}' just1kbot_app 2>/dev/null || echo starting)"
        caddy_s="$(docker inspect --format='{{.State.Status}}' just1kbot_caddy 2>/dev/null || echo starting)"
        migrate_s="$(docker inspect --format='{{.State.Status}}/{{.State.ExitCode}}' just1kbot_migrate 2>/dev/null || echo missing)"

        local caddy_ok=false
        if [ "$caddy_s" = "running" ]; then
            caddy_ok=true
        fi

        if [[ "$migrate_s" == "exited/"* ]] && [[ "$migrate_s" != "exited/0" ]]; then
            echo ""
            error "Ошибка миграции базы данных после обновления: $migrate_s"
            docker compose logs migrate
            update_ok=false
            break
        fi

        if [ "$db_h" = "healthy" ] && [ "$bot_h" = "healthy" ] && [ "$caddy_ok" = "true" ]; then
            update_ok=true
            break
        fi

        printf "."
        sleep 2
        elapsed=$((elapsed + 2))
    done

    echo ""
    if [ "$update_ok" = "true" ]; then
        log "Все сервисы успешно обновлены и работают (Healthy)!"

        # Закрепление безопасных прав доступа на хосте
        chmod 600 "${PROJECT_DIR}/.env" 2>/dev/null || true
        chmod 700 "${PROJECT_DIR}/backups" 2>/dev/null || true
        apply_sysctl_hardening
        ensure_subscription_domains_caddy
        if [[ "${TRUSTED_PROXIES_ENV_CHANGED:-0}" == "1" ]]; then
            info "Обновлён список CADDY_TRUSTED_PROXIES — пересоздаю caddy..."
            if ! dc_up caddy; then
                error "Не удалось пересоздать caddy после обновления CADDY_TRUSTED_PROXIES!"
                _warn_if_stashed "$did_stash"
                return 1
            fi
        elif docker inspect --format='{{.State.Status}}' just1kbot_caddy 2>/dev/null | grep -q "^running$"; then
            info "Применение актуальной конфигурации Caddy (reload)..."
            if ! docker exec just1kbot_caddy caddy reload --config /etc/caddy/Caddyfile 2>/dev/null; then
                warn "Не удалось применить новую конфигурацию Caddy (активная конфигурация сохранена без простоя сервиса)."
            fi
        fi

        if [ "$did_stash" = "true" ]; then
            echo ""
            warn "⚠️ ВНИМАНИЕ: Ваши локальные изменения сохранены в git stash (stash@{0}) и НЕ были применены автоматически."
            info "Для просмотра сохранённых изменений: git stash show -p"
            info "Для применения изменений к обновлённому коду: git stash pop"
        fi

    else
        error "Сервисы не смогли перейти в состояние Healthy после обновления!"
        if [[ "$migrations_applied" == "true" ]]; then
            warn "ВАЖНО: Миграции базы данных уже были применены к PostgreSQL."
        fi
        local bot_err_logs=""
        bot_err_logs="$(docker compose logs --tail=50 bot 2>/dev/null || true)"
        echo "$bot_err_logs"
        if [[ "$migrations_applied" == "true" ]]; then
            echo ""
            warn "🚨 Автоматический откат исходного кода (git reset --hard) ЗАБЛОКИРОВАН:"
            warn "Миграции базы данных (Alembic) уже успешно применены к PostgreSQL."
            warn "Откат кода к предыдущей версии ($rollback_commit) приведёт к несовместимости схемы БД и сбою сервиса."
            if [[ -n "$pre_update_backup" ]] && [[ -f "$pre_update_backup" ]]; then
                warn "Если требуется полный откат (включая БД), сначала восстановите базу данных:"
                echo -e "${BOLD}${YELLOW}    just1kbot restore $pre_update_backup${NC}"
                warn "И затем переключите код на предыдущий коммит:"
                echo -e "${BOLD}${YELLOW}    git reset --hard $rollback_commit && just1kbot restart${NC}"
            else
                warn "Для полного восстановления рабочей базы данных выполните: just1kbot restore"
            fi
            print_ai_diagnostic_report \
                "Just1kBot Update Healthcheck Failure" \
                "Сервисы не смогли перейти в состояние Healthy, но миграции БД уже применены" \
                "Автоматический откат кода заблокирован (защита от рассинхронизации схемы БД)" \
                "$bot_err_logs" \
                "1. Проверьте логи сервисов: just1kbot logs bot\n2. Исправьте ошибку запуска или выполните полный откат с восстановлением БД: just1kbot restore $pre_update_backup"
            _warn_if_stashed "$did_stash"
            return 1
        fi
        if [[ -n "$rollback_commit" ]]; then
            echo ""
            warn "🚨 Выполняем возврат исходного кода к предыдущему коммиту ($rollback_commit)..."
            git reset --hard "$rollback_commit"
            dc_up --build || true
            if [[ -f Caddyfile ]] && docker inspect just1kbot_caddy >/dev/null 2>&1; then
                local rb_host_inode="" rb_ctr_inode=""
                rb_host_inode="$(stat -c '%i' Caddyfile 2>/dev/null || true)"
                rb_ctr_inode="$(docker exec just1kbot_caddy stat -c '%i' /etc/caddy/Caddyfile 2>/dev/null || true)"
                if [[ -z "$rb_ctr_inode" ]] || { [[ -n "$rb_host_inode" ]] && [[ "$rb_host_inode" != "$rb_ctr_inode" ]]; }; then
                    info "Контейнер caddy не запущен или Caddyfile изменился при откате — пересоздаю контейнер caddy..."
                    dc_up --no-deps --force-recreate caddy || true
                fi
            fi

            info "Проверка работоспособности сервисов после отката кода..."
            local rb_timeout=60
            local rb_elapsed=0
            local rb_healthy=false

            while [ "$rb_elapsed" -lt "$rb_timeout" ]; do
                local rb_db rb_bot rb_caddy
                rb_db="$(docker inspect --format='{{.State.Health.Status}}' just1kbot_db 2>/dev/null || echo starting)"
                rb_bot="$(docker inspect --format='{{.State.Health.Status}}' just1kbot_app 2>/dev/null || echo starting)"
                rb_caddy="$(docker inspect --format='{{.State.Status}}' just1kbot_caddy 2>/dev/null || echo starting)"

                local rb_caddy_ok=false
                if [ "$rb_caddy" = "running" ]; then
                    rb_caddy_ok=true
                fi

                if [ "$rb_db" = "healthy" ] && [ "$rb_bot" = "healthy" ] && [ "$rb_caddy_ok" = "true" ]; then
                    rb_healthy=true
                    break
                fi
                printf "."
                sleep 2
                rb_elapsed=$((rb_elapsed + 2))
            done
            echo ""

            if [ "$rb_healthy" = "true" ]; then
                warn "⚠️ Исходный код возвращён к коммиту $rollback_commit. Сервисы запущены."
                warn "Обратите внимание: схема базы данных осталась в обновлённом состоянии."
                if [[ -n "$pre_update_backup" ]] && [[ -f "$pre_update_backup" ]]; then
                    warn "Для полного возврата схемы БД к исходному состоянию перед обновлением выполните:"
                    echo -e "${BOLD}${YELLOW}    just1kbot restore $pre_update_backup${NC}"
                fi
                print_ai_diagnostic_report \
                    "Just1kBot Update Rollback" \
                    "Новая версия не прошла healthcheck. Выполнен откат кода к $rollback_commit" \
                    "Контейнеры возвращены к предыдущей версии, но схема БД могла обновиться" \
                    "$bot_err_logs" \
                    "1. Проверьте логи бота: just1kbot logs bot\n2. При необходимости восстановите БД: just1kbot restore $pre_update_backup"
            else
                error "КРИТИЧЕСКАЯ ОШИБКА: Сервисы не смогли подняться после отката кода!"
                warn "Вероятная причина: применённая миграция изменила схему БД и несовместима со старой версией кода."
                if [[ -n "$pre_update_backup" ]] && [[ -f "$pre_update_backup" ]]; then
                    warn "Для полного восстановления рабочей базы данных выполните:"
                    echo -e "${BOLD}${YELLOW}    just1kbot restore $pre_update_backup${NC}"
                else
                    warn "Для полного восстановления рабочей базы данных выполните: just1kbot restore"
                fi
                print_ai_diagnostic_report \
                    "Just1kBot Critical Rollback Failure" \
                    "Сервисы старой версии не смогли подняться после отката кода" \
                    "Схема БД несовместима со старой версией кода" \
                    "$(docker compose ps 2>/dev/null || true)\n\n$bot_err_logs" \
                    "1. Немедленно восстановите рабочую базу данных: just1kbot restore $pre_update_backup\n2. Проверьте логи: just1kbot logs bot"
            fi
        fi
        _warn_if_stashed "$did_stash"
        return 1
    fi

    _warn_if_stashed "$did_stash"

    if [[ -t 0 ]]; then
        info "Просмотр последних логов бота:"
        echo -e "${CYAN}Нажмите Ctrl+C для возврата в меню...${NC}\n"
        cmd_logs "bot"
    fi
}

# Вспомогательная функция ротации бэкапов
rotate_backups() {
    local keep_count="${1:-14}"
    local backups=()
    while IFS= read -r f; do
        [[ -n "$f" ]] && backups+=("$f")
    done < <(find backups/ -maxdepth 1 -name "*.sql.gz.age" -type f 2>/dev/null | sort -r)

    local total="${#backups[@]}"
    if (( total > keep_count )); then
        local to_delete=$(( total - keep_count ))
        info "Ротация бэкапов: найдено $total копий (лимит хранения: $keep_count). Удаление $to_delete устаревших бэкапов..."
        for (( i=keep_count; i<total; i++ )); do
            local old_file="${backups[$i]}"
            if [[ -f "$old_file" ]]; then
                rm -f "$old_file"
                log "Удален устаревший бэкап: $(basename "$old_file")"
            fi
        done
    fi
}

# --- 4. Создание бэкапа ---
cmd_backup() {
    echo -e "\n${BOLD}${BLUE}=== 💾 СОЗДАНИЕ ЗАШИФРОВАННОГО БЭКАПА БД ===${NC}\n"
    mkdir -p backups
    chmod 700 backups 2>/dev/null || true

    # Способ 1: Прямой дамп из работающего контейнера db + шифрование age (быстро и надежно).
    # Если настроена удаленная выгрузка (Google Drive или BACKUP_REMOTE_URI), используется Способ 2 (контейнер backup с rclone).
    local gdrive_enabled remote_uri
    gdrive_enabled=$(grep -E "^GDRIVE_BACKUP_ENABLED=" "${PROJECT_DIR}/.env" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || echo "")
    remote_uri=$(grep -E "^BACKUP_REMOTE_URI=" "${PROJECT_DIR}/.env" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || echo "")

    if [[ "$gdrive_enabled" != "true" && -z "$remote_uri" ]] && command -v age >/dev/null 2>&1 && [[ -f "${PROJECT_DIR}/.env" ]]; then
        local age_recipient
        age_recipient=$(grep -E "^BACKUP_AGE_RECIPIENT=" "${PROJECT_DIR}/.env" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || echo "")
        if [[ -n "$age_recipient" ]]; then
            info "Создание зашифрованного дампа PostgreSQL..."
            local ts
            ts=$(date +%Y%m%d_%H%M%S)
            local backup_file="backups/just1kbot_${ts}.sql.gz.age"
            local tmp_backup_dir
            tmp_backup_dir=$(mktemp -d -t just1kbot-backup-XXXXXX)
            local tmp_gz="${tmp_backup_dir}/backup.sql.gz"
            local dump_err="${tmp_backup_dir}/backup.err"

            local pg_user pg_db
            pg_user="$(get_env_var "POSTGRES_USER" "just1kbot")"
            pg_db="$(get_env_var "POSTGRES_DB" "just1kbot_bot")"

            set +e
            docker compose exec -T db pg_dump -U "$pg_user" -d "$pg_db" 2>"$dump_err" | gzip > "$tmp_gz"
            local dump_status=("${PIPESTATUS[@]}")
            set -e
            if [[ "${dump_status[0]}" -eq 0 ]] && [[ "${dump_status[1]}" -eq 0 ]]; then
                if [[ -s "$tmp_gz" ]] && gzip -t "$tmp_gz" 2>/dev/null; then
                    if age -r "$age_recipient" -o "$backup_file" "$tmp_gz" 2>/dev/null; then
                        chmod 600 "$backup_file" 2>/dev/null || true
                        rm -rf "$tmp_backup_dir"
                        log "Бэкап успешно создан: ${BOLD}${backup_file}${NC}"
                        # shellcheck disable=SC2012
                        ls -lh "$backup_file" | awk '{print "Размер: " $5 ", Создан: " $6 " " $7 " " $8}'
                        LAST_BACKUP_FILE="$backup_file"
                        rotate_backups 14
                        return 0
                    else
                        warn "Ошибка шифрования дампа утилитой age."
                    fi
                else
                    warn "Дамп PostgreSQL пуст или поврежден (gzip integrity check failed)."
                fi
            else
                warn "Ошибка выполнения pg_dump в контейнере db (pg_dump code=${dump_status[0]}, gzip code=${dump_status[1]})."
            fi

            if [[ -s "$dump_err" ]]; then
                warn "pg_dump stderr: $(tail -n 3 "$dump_err")"
            fi
            rm -rf "$tmp_backup_dir"
        fi
    fi

    # Способ 2: Через отдельный контейнер backup (compose profile tools)
    if docker compose --profile tools run --rm backup; then
        local latest_backup
        latest_backup=$(find backups/ -maxdepth 1 -name "*.sql.gz.age" -type f 2>/dev/null | sort -r | head -1 || echo "")
        if [[ -n "$latest_backup" ]] && [[ -f "$latest_backup" ]] && [[ -s "$latest_backup" ]]; then
            chmod 600 "$latest_backup" 2>/dev/null || true
            log "Бэкап успешно создан: ${BOLD}${latest_backup}${NC}"
            # shellcheck disable=SC2012
            ls -lh "$latest_backup" | awk '{print "Размер: " $5 ", Создан: " $6 " " $7 " " $8}'
            LAST_BACKUP_FILE="$latest_backup"
            rotate_backups 14
            return 0
        fi
    fi

    error "Ошибка при создании бэкапа базы данных."
    return 1
}

# --- 5. Безопасное восстановление из бэкапа ---
# shellcheck disable=SC2120
cmd_restore() {
    local direct_backup_file="${1:-}"
    echo -e "\n${BOLD}${RED}╔══════════════════════════════════════════════════════════════════════════════╗${NC}"
    echo -e "${BOLD}${RED}║                 ⚠️  ВНИМАНИЕ: ВОССТАНОВЛЕНИЕ БАЗЫ ДАННЫХ                    ║${NC}"
    echo -e "${BOLD}${RED}╠══════════════════════════════════════════════════════════════════════════════╣${NC}"
    echo -e "${BOLD}${RED}║ Данная операция ПОЛНОСТЬЮ УДАЛИТ текущую базу данных и перезапишет её        ║${NC}"
    echo -e "${BOLD}${RED}║ данными из выбранной резервной копии!                                        ║${NC}"
    echo -e "${BOLD}${RED}╚══════════════════════════════════════════════════════════════════════════════╝${NC}\n"

    read -r -p "Для подтверждения введите слово 'RESTORE' заглавными буквами: " confirm_code
    if [[ "$confirm_code" != "RESTORE" ]]; then
        info "Восстановление отменено."
        return 0
    fi

    local selected_backup=""
    if [[ -n "$direct_backup_file" ]] && [[ -f "$direct_backup_file" ]]; then
        selected_backup="$direct_backup_file"
        info "Выбран файл для восстановления: $selected_backup"
    else
        # Поиск доступных бэкапов
        local backups_list=()
        while IFS= read -r f; do
            [[ -n "$f" ]] && backups_list+=("$f")
        done < <(find backups/ -maxdepth 1 -name "*.sql.gz.age" 2>/dev/null | sort -r)

        if [ "${#backups_list[@]}" -eq 0 ]; then
            error "В директории ./backups/ не найдено файлов .sql.gz.age для восстановления."
            return 1
        fi

        echo -e "\nДоступные резервные копии:"
        local i=1
        for b in "${backups_list[@]}"; do
            local sz
            # shellcheck disable=SC2012
            sz=$(ls -lh "$b" | awk '{print $5}')
            echo -e "  [${BOLD}$i${NC}] $b ($sz)"
            i=$((i+1))
        done

        echo ""
        read -r -p "Выберите номер файла для восстановления [1-${#backups_list[@]}]: " choice_idx
        if ! [[ "$choice_idx" =~ ^[0-9]+$ ]] || [ "$choice_idx" -lt 1 ] || [ "$choice_idx" -gt "${#backups_list[@]}" ]; then
            error "Неверный выбор."
            return 1
        fi

        selected_backup="${backups_list[$((choice_idx-1))]}"
        info "Выбран файл для восстановления: $selected_backup"
    fi

    # Запрос приватного ключа age
    local age_key_file=""
    if [[ -f "backup_private_key.txt" ]]; then
        info "Обнаружен локальный ключ: backup_private_key.txt"
        age_key_file="backup_private_key.txt"
    elif [[ -f "/root/just1kbot_backup_private_key.txt" ]]; then
        info "Обнаружен системный ключ: /root/just1kbot_backup_private_key.txt"
        age_key_file="/root/just1kbot_backup_private_key.txt"
    fi

    if [[ -z "$age_key_file" ]]; then
        read -r -p "Укажите путь к файлу с приватным age-ключом (например /root/key.txt): " custom_key_path
        if [[ -f "$custom_key_path" ]]; then
            age_key_file="$custom_key_path"
        else
            error "Файл ключа '$custom_key_path' не найден."
            return 1
        fi
    fi
    # Изолированная временная директория с гарантированной очисткой
    local tmp_dir
    tmp_dir=$(mktemp -d -t just1kbot-restore-XXXXXX)
    local tmp_gz="${tmp_dir}/dump.sql.gz"
    local tmp_sql="${tmp_dir}/dump.sql"

    # pg_user/pg_db were previously resolved as `local` inside cmd_backup and
    # therefore undefined here (crash under `set -u`). Resolve them locally.
    local pg_user pg_db
    pg_user="$(get_env_var "POSTGRES_USER" "just1kbot")"
    pg_db="$(get_env_var "POSTGRES_DB" "just1kbot_bot")"

    local restore_success=0
    local old_umask
    old_umask="$(umask)"

    cleanup_restore() {
        umask "$old_umask"
        [[ -n "$tmp_dir" && -d "$tmp_dir" ]] && rm -rf "$tmp_dir" || true
        if [[ "$restore_success" -eq 0 ]]; then
            docker compose start bot >/dev/null 2>&1 || true
        fi
        trap - EXIT INT TERM
    }

    on_restore_interrupt() {
        cleanup_restore
        exit 130
    }

    on_restore_terminate() {
        cleanup_restore
        exit 143
    }

    # Гарантируем запуск бота и удаление временных файлов при любых ошибках
    # shellcheck disable=SC2064
    trap cleanup_restore EXIT
    trap on_restore_interrupt INT
    trap on_restore_terminate TERM

    info "1/5. Расшифровка бэкапа ключом age..."
    if ! age -d -i "$age_key_file" "$selected_backup" > "$tmp_gz"; then
        error "Ошибка расшифровки: неверный приватный ключ age."
        cleanup_restore
        return 1
    fi

    info "2/5. Распаковка архива gzip..."
    gunzip -c "$tmp_gz" > "$tmp_sql"
    rm -f "$tmp_gz"

    info "3/5. Остановка бота перед восстановлением..."
    docker compose stop bot

    # Страховочный дамп текущего состояния БД сохраняется в ./backups/ (НЕ во
    # временной директории): он должен пережить завершение restore, чтобы к
    # нему можно было вернуться, если выбранный бэкап оказался неудачным.
    info "3.1/5. Создание предварительного страховочного дампа текущей БД..."
    local restore_ts
    restore_ts=$(date +%Y%m%d_%H%M%S)
    local pre_restore_backup_file="${PROJECT_DIR}/backups/pre_restore_${restore_ts}.sql.gz"
    mkdir -p "${PROJECT_DIR}/backups"
    # Safety dump is a hard precondition of the destructive phase. Fail-closed:
    # pg_dump/gzip failure (pipefail is global) or an invalid archive aborts
    # restore BEFORE any DROP DATABASE. No plaintext dump with loose perms.
    umask 077
    if ! docker compose exec -T db pg_dump -U "$pg_user" -d "$pg_db" 2>/dev/null | gzip -c > "$pre_restore_backup_file"; then
        error "Не удалось создать страховочный дамп текущей БД. Восстановление отменено — база НЕ изменена."
        cleanup_restore
        return 1
    fi
    if ! gzip -t "$pre_restore_backup_file" 2>/dev/null || [[ ! -s "$pre_restore_backup_file" ]]; then
        error "Страховочный дамп пуст или повреждён. Восстановление отменено — база НЕ изменена."
        cleanup_restore
        return 1
    fi

    info "4/5. Полная переинициализация базы данных и накат дампа..."
    # Destructive phase is strict: any dropdb/createdb failure aborts BEFORE
    # the database is left in a partially reinitialized state.
    if ! docker compose exec -T db dropdb -U "$pg_user" --if-exists "$pg_db" >/dev/null 2>&1; then
        error "Не удалось удалить текущую базу данных '$pg_db'. Восстановление отменено."
        cleanup_restore
        return 1
    fi
    if ! docker compose exec -T db createdb -U "$pg_user" "$pg_db"; then
        error "Не удалось создать базу данных '$pg_db' после удаления. Автоматический откат невозможен — восстановите исходное состояние вручную из: $pre_restore_backup_file"
        cleanup_restore
        return 1
    fi

    if ! docker compose exec -T db psql -U "$pg_user" -d "$pg_db" -v ON_ERROR_STOP=1 < "$tmp_sql"; then
        error "Ошибка при накате SQL дампа в PostgreSQL!"
        if [[ -s "$pre_restore_backup_file" ]]; then
            warn "Попытка отката к состоянию базы данных до начала операции восстановления..."
            # Rollback is also strict: if reinitialize+replay of the safety
            # dump cannot be completed, say so loudly instead of pretending.
            if docker compose exec -T db dropdb -U "$pg_user" --if-exists "$pg_db" >/dev/null 2>&1 \
                && docker compose exec -T db createdb -U "$pg_user" "$pg_db" \
                && gunzip -c "$pre_restore_backup_file" | docker compose exec -T db psql -U "$pg_user" -d "$pg_db" -v ON_ERROR_STOP=1 >/dev/null 2>&1; then
                warn "Исходное состояние базы данных возвращено."
            else
                warn "Автоматический откат не удался. Страховочный дамп сохранён: $pre_restore_backup_file — восстановите его вручную."
            fi
        fi
        cleanup_restore
        return 1
    fi

    restore_success=1
    cleanup_restore

    # Страховочный дамп сохранён в ./backups/ и переживает restore; храним
    # ограниченное окно последних дампов, чтобы каталог не рос бесконечно.
    find "${PROJECT_DIR}/backups" -name "pre_restore_*.sql.gz" -mtime +14 -delete 2>/dev/null || true
    if [[ -s "$pre_restore_backup_file" ]]; then
        chmod 600 "$pre_restore_backup_file" 2>/dev/null || true
        log "Страховочный дамп состояния до восстановления сохранён: ${BOLD}${pre_restore_backup_file}${NC}"
    fi

    info "5/5. Запуск контейнера бота..."
    docker compose start bot

    log "База данных успешно восстановлена из $selected_backup!"
}

# --- 5.1. Настройка Google Drive бэкапа (Интерактивный мастер) ---
cmd_setup_gdrive() {
    echo -e "\n${BOLD}${BLUE}=== ☁️ НАСТРОЙКА АВТОМАТИЧЕСКОЙ ВЫГРУЗКИ В GOOGLE DRIVE ===${NC}\n"

    local env_file="${PROJECT_DIR}/.env"
    if [[ ! -f "$env_file" ]]; then
        error "Файл конфигурации .env не найден в ${PROJECT_DIR}!"
        return 1
    fi

    local rclone_conf="${PROJECT_DIR}/backups/rclone.conf"
    mkdir -p "${PROJECT_DIR}/backups"
    chmod 700 "${PROJECT_DIR}/backups" 2>/dev/null || true

    # Чтение текущих значений
    local cur_enabled cur_folder cur_client_id cur_client_secret cur_retention
    cur_enabled=$(grep -E "^GDRIVE_BACKUP_ENABLED=" "$env_file" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || echo "false")
    cur_retention=$(grep -E "^GDRIVE_RETENTION_DAYS=" "$env_file" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || echo "14")
    cur_folder=""
    cur_client_id=""
    cur_client_secret=""

    if [[ -f "$rclone_conf" ]]; then
        cur_folder=$(grep -E '^[[:space:]]*root_folder_id[[:space:]]*=' "$rclone_conf" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || echo "")
        cur_client_id=$(grep -E '^[[:space:]]*client_id[[:space:]]*=' "$rclone_conf" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || echo "")
        cur_client_secret=$(grep -E '^[[:space:]]*client_secret[[:space:]]*=' "$rclone_conf" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || echo "")
    fi

    echo -e "Текущий статус: $( [[ "$cur_enabled" == "true" ]] && echo -e "${GREEN}ВКЛЮЧЕН${NC}" || echo -e "${YELLOW}ОТКЛЮЧЕН${NC}" )"
    if [[ -n "$cur_folder" ]]; then
        echo -e "ID целевой папки: ${BOLD}${cur_folder}${NC}"
    fi
    echo ""

    # Вопрос: Включить или отключить
    local enable_choice
    local prompt_en="[Y/n]"
    [[ "$cur_enabled" == "false" ]] && prompt_en="[y/N]"
    read -r -p "Включить автоматическую выгрузку бэкапов в Google Drive? $prompt_en: " enable_choice
    enable_choice="${enable_choice:-$( [[ "$cur_enabled" == "true" ]] && echo "y" || echo "n" )}"

    if [[ "$enable_choice" =~ ^[Nn]$ ]]; then
        set_env_var "GDRIVE_BACKUP_ENABLED" "false"
        log "Автоматическая выгрузка в Google Drive отключена (GDRIVE_BACKUP_ENABLED=false)."
        return 0
    fi

    echo -e "\n${CYAN}--- Шаг 1 из 5: Папка на Google Диске ---${NC}"
    echo "Откройте папку на drive.google.com и скопируйте ID (или полную ссылку) из адресной строки"
    local folder_input
    while true; do
        read -r -p "Введите ID или ссылку на папку Google Drive${cur_folder:+ [текущий: $cur_folder]}: " folder_input
        folder_input="${folder_input:-$cur_folder}"
        folder_input=$(echo "$folder_input" | tr -d " '\"\r\n\t")
        if [[ "$folder_input" =~ folders/([a-zA-Z0-9_-]+) ]]; then
            folder_input="${BASH_REMATCH[1]}"
            info "ID папки успешно извлечен из ссылки: $folder_input"
        fi
        if [[ "$folder_input" =~ ^[a-zA-Z0-9_-]{15,64}$ ]]; then
            break
        fi
        warn "Некорректный ID папки (ожидается идентификатор Google Drive от 15 до 64 символов)!"
    done

    echo -e "\n${CYAN}--- Шаг 2 из 5: Google OAuth Client ID ---${NC}"
    echo "Client ID из Google Cloud Console (Desktop application)"
    local client_id_input
    while true; do
        read -r -p "Введите Client ID${cur_client_id:+ [Enter чтобы оставить текущий]}: " client_id_input
        client_id_input="${client_id_input:-$cur_client_id}"
        client_id_input=$(echo "$client_id_input" | tr -d " '\"\r\n\t")
        if [[ -n "$client_id_input" ]]; then
            break
        fi
        warn "Client ID обязателен для работы персонального OAuth приложения!"
    done

    echo -e "\n${CYAN}--- Шаг 3 из 5: Google OAuth Client Secret ---${NC}"
    echo "Client Secret из Google Cloud Console (ввод скрыт для безопасности)"
    local client_secret_input
    while true; do
        read -r -s -p "Введите Client Secret${cur_client_secret:+ [Enter чтобы оставить текущий]}: " client_secret_input
        echo ""
        client_secret_input="${client_secret_input:-$cur_client_secret}"
        client_secret_input=$(echo "$client_secret_input" | tr -d " '\"\r\n\t")
        if [[ -n "$client_secret_input" ]]; then
            info "Client Secret принят."
            break
        fi
        warn "Client Secret обязателен! Попробуйте снова."
    done

    echo -e "\n${CYAN}--- Шаг 4 из 5: OAuth токен авторизации ---${NC}"
    echo "Токен получается на вашем ПК командой: rclone authorize \"drive\" \"CLIENT_ID\" \"CLIENT_SECRET\""
    echo "Вставьте полученный JSON-токен целиком (ввод скрыт для безопасности):"
    local token_input clean_token
    while true; do
        read -r -s -p "Вставьте JSON токен: " token_input
        echo ""
        # Если пользователь передал Base64, пробуем декодировать
        if [[ "$token_input" != \{* ]] && echo "$token_input" | base64 -d >/dev/null 2>&1; then
            token_input=$(echo "$token_input" | base64 -d 2>/dev/null || echo "$token_input")
        fi

        clean_token=$(printf '%s' "$token_input" | python3 -c "import json, sys; d = json.load(sys.stdin); assert isinstance(d, dict) and d.get('refresh_token'); print(json.dumps(d))" 2>/dev/null || echo "")

        if [[ -n "$clean_token" ]]; then
            info "OAuth токен успешно проверен и принят."
            break
        else
            warn "Вставленный токен некорректен: требуется валидный JSON rclone с полем 'refresh_token'. Попробуйте снова."
        fi
    done

    echo -e "\n${CYAN}--- Шаг 5 из 5: Срок хранения бэкапов ---${NC}"
    local retention_input
    read -r -p "Срок хранения бэкапов в Google Drive (в днях) [${cur_retention:-14}]: " retention_input
    retention_input="${retention_input:-${cur_retention:-14}}"
    if ! [[ "$retention_input" =~ ^[0-9]+$ ]] || [ "$retention_input" -le 0 ]; then
        retention_input="14"
    fi

    # Резервная копия существующей конфигурации на случай отката при неудачном тесте
    local prev_conf_backup=""
    local tmp_conf=""
    local setup_committed=0
    local prev_enabled="$cur_enabled"
    local prev_retention="$cur_retention"

    cleanup_setup_gdrive() {
        [[ -n "$tmp_conf" && -f "$tmp_conf" ]] && rm -f "$tmp_conf" || true
        if [[ "$setup_committed" -eq 0 ]]; then
            if [[ -n "$prev_conf_backup" && -s "$prev_conf_backup" ]]; then
                mv -f "$prev_conf_backup" "$rclone_conf" 2>/dev/null || true
                chmod 600 "$rclone_conf" 2>/dev/null || true
                set_env_var "GDRIVE_BACKUP_ENABLED" "$prev_enabled"
                set_env_var "GDRIVE_RETENTION_DAYS" "$prev_retention"
            elif [[ -n "$prev_conf_backup" ]]; then
                rm -f "$prev_conf_backup" "$rclone_conf" 2>/dev/null || true
            fi
        else
            [[ -n "$prev_conf_backup" && -f "$prev_conf_backup" ]] && rm -f "$prev_conf_backup" || true
        fi
        return 0
    }

    on_setup_interrupt() {
        cleanup_setup_gdrive
        exit 130
    }

    on_setup_terminate() {
        cleanup_setup_gdrive
        exit 143
    }

    # shellcheck disable=SC2064
    trap cleanup_setup_gdrive EXIT
    trap on_setup_interrupt INT
    trap on_setup_terminate TERM

    if [[ -f "$rclone_conf" ]]; then
        prev_conf_backup=$(mktemp "${PROJECT_DIR}/backups/rclone.bak.XXXXXX")
        if ! cp -a "$rclone_conf" "$prev_conf_backup"; then
            error "Не удалось создать резервную копию существующей конфигурации $rclone_conf."
            rm -f "$prev_conf_backup"
            prev_conf_backup=""
            setup_committed=1
            return 1
        fi
        chmod 600 "$prev_conf_backup"
    fi

    # Атомарное сохранение в backups/rclone.conf
    tmp_conf=$(mktemp "${PROJECT_DIR}/backups/rclone.tmp.XXXXXX")
    cat <<EOF > "$tmp_conf"
[gdrive]
type = drive
scope = drive
client_id = ${client_id_input}
client_secret = ${client_secret_input}
token = ${clean_token}
root_folder_id = ${folder_input}
EOF
    chmod 600 "$tmp_conf"
    mv -f "$tmp_conf" "$rclone_conf"
    tmp_conf=""
    chmod 600 "$rclone_conf"

    # Сохранение флагов в .env (без хранения токенов в .env!)
    set_env_var "GDRIVE_BACKUP_ENABLED" "true"
    set_env_var "GDRIVE_RETENTION_DAYS" "${retention_input}"
    # Очистка устаревших переменных из .env для исключения утечки
    sed -i -E '/^[[:space:]]*GDRIVE_FOLDER_ID=/d; /^[[:space:]]*GDRIVE_TOKEN_BASE64=/d; /^[[:space:]]*GDRIVE_SA_BASE64=/d; /^[[:space:]]*GDRIVE_SA_FILE=/d' "$env_file" 2>/dev/null || true
    chmod 600 "$env_file" 2>/dev/null || true

    log "Конфигурация Google Drive успешно сохранена в backups/rclone.conf (права 0600)!"

    # Тестовый запуск
    echo ""
    local test_choice
    read -r -p "Создать зашифрованный бэкап и проверить выгрузку в Google Drive прямо сейчас? [Y/n]: " test_choice
    test_choice="${test_choice:-y}"
    if [[ "$test_choice" =~ ^[Yy]$ ]]; then
        # Гарантируем актуальную сборку backup-образа с rclone перед тестом
        if command -v docker >/dev/null 2>&1 && [[ -f "${PROJECT_DIR}/docker-compose.yml" ]]; then
            info "Проверка и сборка Docker-образа бэкапа..."
            if ! docker compose --profile tools build backup; then
                error "Не удалось собрать Docker-образ бэкапа."
                if [[ -n "$prev_conf_backup" && -s "$prev_conf_backup" ]]; then
                    mv -f "$prev_conf_backup" "$rclone_conf"
                    chmod 600 "$rclone_conf"
                    prev_conf_backup=""
                    set_env_var "GDRIVE_BACKUP_ENABLED" "$prev_enabled"
                    set_env_var "GDRIVE_RETENTION_DAYS" "$prev_retention"
                    warn "Конфигурация Google Drive восстановлена из предыдущего рабочего состояния."
                else
                    rm -f "$rclone_conf" "$prev_conf_backup"
                    prev_conf_backup=""
                    set_env_var "GDRIVE_BACKUP_ENABLED" "false"
                    warn "Выгрузка в Google Drive отключена, временный конфиг удален."
                fi
                setup_committed=1
                cleanup_setup_gdrive
                trap - EXIT INT TERM
                return 1
            fi
        fi

        info "Запуск тестового создания и выгрузки бэкапа..."
        if ! cmd_backup; then
            warn "Тестовая выгрузка завершилась с ошибкой."
            local rollback_choice
            read -r -p "Откатить конфигурацию Google Drive к предыдущему состоянию? [Y/n]: " rollback_choice
            rollback_choice="${rollback_choice:-y}"
            if [[ "$rollback_choice" =~ ^[Yy]$ ]]; then
                if [[ -n "$prev_conf_backup" && -s "$prev_conf_backup" ]]; then
                    mv -f "$prev_conf_backup" "$rclone_conf"
                    chmod 600 "$rclone_conf"
                    prev_conf_backup=""
                    set_env_var "GDRIVE_BACKUP_ENABLED" "$prev_enabled"
                    set_env_var "GDRIVE_RETENTION_DAYS" "$prev_retention"
                    warn "Конфигурация Google Drive восстановлена из предыдущего рабочего состояния."
                else
                    rm -f "$rclone_conf" "$prev_conf_backup"
                    prev_conf_backup=""
                    set_env_var "GDRIVE_BACKUP_ENABLED" "false"
                    warn "Выгрузка в Google Drive отключена, временный конфиг удален."
                fi
            fi
        fi
    fi

    # Снятие trap и очистка временной копии бэкапа конфига
    setup_committed=1
    cleanup_setup_gdrive
    trap - EXIT INT TERM
    return 0
}

# --- 6. Управление сервисами ---
cmd_restart() {
    local service="${1:-bot}"
    echo -e "\n${BOLD}${BLUE}=== ⚡ ПЕРЕЗАПУСК СЕРВИСА: ${service} ===${NC}\n"
    ensure_subscription_domains_caddy
    local _recreated_caddy=0
    if [[ "${TRUSTED_PROXIES_ENV_CHANGED:-0}" == "1" ]]; then
        info "Обновлён список CADDY_TRUSTED_PROXIES — пересоздаю caddy..."
        if ! dc_up caddy; then
            error "Не удалось пересоздать caddy!"
            return 1
        fi
        _recreated_caddy=1
    fi
    if [[ $_recreated_caddy -eq 1 && "$service" == "caddy" ]]; then
        log "Сервис $service пересоздан с актуальным .env."
        return 0
    fi
    if [[ "$service" == "all" ]]; then
        if [[ $_recreated_caddy -eq 1 ]]; then
            local -a other_services=()
            local svc
            while IFS= read -r svc; do
                [[ -n "$svc" && "$svc" != "caddy" ]] && other_services+=("$svc")
            done < <(docker compose ps --services 2>/dev/null || true)
            if [[ ${#other_services[@]} -gt 0 ]]; then
                docker compose restart "${other_services[@]}"
            fi
        else
            docker compose restart
        fi
    else
        docker compose restart "$service"
    fi
    log "Сервис $service перезапущен."
}

cmd_start() {
    echo -e "\n${BOLD}${BLUE}=== 🚀 ЗАПУСК ВСЕХ СЕРВИСОВ ===${NC}\n"
    ensure_subscription_domains_caddy
    dc_up
    log "Сервисы запущены."
}

cmd_stop() {
    echo -e "\n${BOLD}${YELLOW}=== 🛑 ОСТАНОВКА СЕРВИСОВ ===${NC}\n"
    docker compose stop
    log "Сервисы остановлены."
}

# --- 7. Конфигурация (.env) ---
cmd_config() {
    echo -e "\n${BOLD}${BLUE}=== 🔑 РЕДАКТИРОВАНИЕ КОНФИГУРАЦИИ (.env) ===${NC}\n"
    local editor="${EDITOR:-nano}"
    if ! command -v "$editor" >/dev/null 2>&1; then
        editor="nano"
    fi
    "$editor" "${PROJECT_DIR}/.env"

    echo ""
    read -r -p "Применить изменения и пересоздать контейнеры (docker compose up -d --force-recreate)? (Y/n): " apply_restart
    apply_restart="${apply_restart//[[:space:]]/}"
    if [[ -z "$apply_restart" || "$apply_restart" =~ ^[Yy]([Ee][Ss])?$ ]]; then
        info "Пересоздание контейнеров с новыми переменными окружения..."
        ensure_subscription_domains_caddy
        dc_up --force-recreate
        log "Конфигурация успешно применена ко всем контейнерам."
    else
        info "Пересоздание контейнеров пропущено."
    fi
}

# --- 8. Доктор (Диагностика) ---
cmd_doctor() {
    echo -e "\n${BOLD}${BLUE}=== 🩺 ДИАГНОСТИКА СИСТЕМЫ JUST1KBOT ===${NC}\n"
    local has_errors=0

    # 0. Проверка версии ядра Linux
    local kernel_ver
    kernel_ver="$(uname -r 2>/dev/null || echo 'unknown')"
    if [[ "$kernel_ver" =~ ^([0-9]+)\.([0-9]+) ]]; then
        local k_major="${BASH_REMATCH[1]}"
        local k_minor="${BASH_REMATCH[2]}"
        if (( k_major > 5 || (k_major == 5 && k_minor >= 6) )); then
            log "Ядро Linux ($kernel_ver): версия ядра актуальна (OK)."
        else
            warn "Ядро Linux ($kernel_ver) старше 5.6. Рекомендуется ядро >= 5.6 для стабильной работы современных подсистем Docker."
        fi
    else
        info "Версия ядра Linux: $kernel_ver"
    fi

    # 0.1 Проверка параметров ядра защиты от сканирования (ICMP)
    local sysctl_file="${JUST1KBOT_SYSCTL_D_CONF:-/etc/sysctl.d/99-just1kbot.conf}"
    local icmp_ignore="0"
    if [[ -f /proc/sys/net/ipv4/icmp_echo_ignore_all ]]; then
        icmp_ignore="$(cat /proc/sys/net/ipv4/icmp_echo_ignore_all 2>/dev/null || echo '0')"
    fi
    local icmp_persisted=0
    if [[ -f "$sysctl_file" ]] && grep -Eq '^[[:space:]]*net\.ipv4\.icmp_echo_ignore_all[[:space:]]*=[[:space:]]*1' "$sysctl_file" 2>/dev/null; then
        icmp_persisted=1
    fi
    if [[ "$icmp_ignore" == "1" && "$icmp_persisted" -eq 1 ]]; then
        log "Параметр ядра net.ipv4.icmp_echo_ignore_all=1 активен (стелс-режим сохранен в $sysctl_file)."
    elif [[ "$icmp_ignore" == "1" ]]; then
        warn "net.ipv4.icmp_echo_ignore_all=1 активен в ядре, но не зафиксирован в $sysctl_file (до перезагрузки)."
    else
        info "net.ipv4.icmp_echo_ignore_all=$icmp_ignore (ICMP ping активен)."
    fi

    # 1. Docker демон и сокет
    if docker info >/dev/null 2>&1; then
        log "Docker демон активен и отвечает."
    else
        error "Docker демон недоступен (проверьте права пользователя или 'systemctl status docker')!"
        has_errors=1
    fi

    # 2. Прослушивание портов
    local caddy_running
    caddy_running=$(docker inspect --format='{{.State.Status}}' just1kbot_caddy 2>/dev/null || echo "")
    for port in 80 443; do
        local proc=""
        proc=$(run_privileged ss -tlnp 2>/dev/null | grep -E "[:\s]${port}[[:space:]]" || netstat -tlnp 2>/dev/null | grep -E "[:\s]${port}[[:space:]]" || true)
        if [[ -n "$proc" ]]; then
            if echo "$proc" | grep -qE "docker|docker-proxy"; then
                if [ "$caddy_running" = "running" ]; then
                    log "Порт $port слушается веб-сервером Caddy (just1kbot_caddy: running)."
                else
                    warn "Порт $port слушается Docker, но контейнер just1kbot_caddy не запущен (статус: ${caddy_running:-not found})."
                fi
            else
                error "КОНФЛИКТ ПОРТА: Порт $port занят сторонним процессом хоста ($proc), а не Caddy!"
                has_errors=1
            fi
        else
            warn "Порт $port не слушается. Проверьте статус контейнера Caddy (docker compose logs caddy)."
        fi
    done

    # 2.1 Проверка фаервола UFW хоста (аудит периметра, поиск мёртвых и посторонних портов)
    if command -v ufw >/dev/null 2>&1 && run_privileged env LC_ALL=C ufw status 2>/dev/null | grep -qi "Status: active"; then
        log "Фаервол UFW активен."
        local ufw_status_verbose
        ufw_status_verbose="$(run_privileged env LC_ALL=C ufw status verbose 2>/dev/null || true)"

        # Проверка политики входящего трафика по умолчанию
        if echo "$ufw_status_verbose" | grep -qi "Default: allow (incoming)"; then
            warn "КРИТИЧЕСКАЯ УЯЗВИМОСТЬ: Входящая политика UFW по умолчанию установлена в ALLOW (все входящие порты открыты)!"
            info "Рекомендация: установите безопасную политику по умолчанию: sudo ufw default deny incoming"
        fi

        # Снимаем один снимок слушающих сокетов в системе
        local ss_tcp_listen ss_udp_listen
        ss_tcp_listen="$(run_privileged ss -tlnp 2>/dev/null || true)"
        ss_udp_listen="$(run_privileged ss -ulnp 2>/dev/null || true)"

        local live_ssh_ports=()
        while read -r sp; do
            [[ -n "$sp" && "$sp" =~ ^[0-9]+$ ]] && live_ssh_ports+=("$sp")
        done < <(echo "$ss_tcp_listen" | grep -E 'users:.*"sshd"' | awk '{print $4}' | rev | cut -d: -f1 | rev | grep -v '^127\.' || true)
        [[ ${#live_ssh_ports[@]} -eq 0 ]] && live_ssh_ports=("22")

        # Извлекаем все строки правил ALLOW (пропуская заголовки и разделители)
        local ufw_rules_raw
        ufw_rules_raw="$(echo "$ufw_status_verbose" | grep -vE '^(Status:|Logging:|Default:|New profiles:|To[[:space:]]+Action|--+[[:space:]]+--+)' | grep -E '[[:space:]]ALLOW([[:space:]]|$)' || true)"

        if [[ -n "$ufw_rules_raw" ]]; then
            local warned_dead_targets=()
            local warned_public_targets=()
            while read -r rule_line; do
                [[ -z "$rule_line" ]] && continue
                # Очищаем (v6) и профили в круглых скобках вида '(Nginx Full)'
                local clean_line
                clean_line=$(echo "$rule_line" | sed -E 's/\(v6\)//g' | sed -E 's/\([^\)]+\)//g')
                clean_line="$(echo "$clean_line" | xargs)"
                [[ -z "$clean_line" ]] && continue

                # Разбираем To, Action, Direction, From
                local raw_target action direction from_part
                raw_target=$(echo "$clean_line" | awk '{print $1}')
                action=$(echo "$clean_line" | awk '{print $2}')

                # Если после Action указано направление (IN, OUT, FWD)
                local token3
                token3=$(echo "$clean_line" | awk '{print $3}')
                if [[ "$token3" == "IN" || "$token3" == "OUT" || "$token3" == "FWD" ]]; then
                    direction="$token3"
                    from_part=$(echo "$clean_line" | awk '{$1=""; $2=""; $3=""; print $0}' | xargs)
                else
                    direction="IN"
                    from_part=$(echo "$clean_line" | awk '{$1=""; $2=""; print $0}' | xargs)
                fi

                # Фильтруем: проверяем только входящие разрешающие правила
                [[ "$action" != "ALLOW" ]] && continue
                [[ "$direction" != "IN" ]] && continue

                # Проверяем, открыт ли порт наружу (Anywhere / 0.0.0.0/0 / ::/0)
                local is_public=0
                if echo "$from_part" | grep -qiE "(Anywhere|Везде|0\.0\.0\.0/0|::/0)"; then
                    is_public=1
                fi

                # Нормализуем цель: порт/протокол или профиль приложения
                local norm_target proto ports_to_check=()
                norm_target="$raw_target"
                if [[ "$norm_target" == *"/"* ]]; then
                    proto="${norm_target#*/}"
                    local raw_ports="${norm_target%/*}"
                    # Разворачиваем составные порты 80,443 -> [80, 443]
                    local old_ifs="$IFS"
                    IFS=',' read -ra port_arr <<< "$raw_ports"
                    IFS="$old_ifs"
                    for p in "${port_arr[@]}"; do
                        [[ -n "$p" ]] && ports_to_check+=("$p")
                    done
                elif [[ "$norm_target" =~ ^[0-9]+$ ]]; then
                    proto="any"
                    ports_to_check+=("$norm_target")
                else
                    # Профиль приложения без явного номера порта (OpenSSH, Nginx Full и др.)
                    proto="tcp"
                    case "$norm_target" in
                        OpenSSH|openssh) ports_to_check+=("22") ;;
                        "Nginx HTTP") ports_to_check+=("80") ;;
                        "Nginx HTTPS") ports_to_check+=("443") ;;
                        "Nginx Full") ports_to_check+=("80" "443") ;;
                        *) ports_to_check+=("$norm_target") ;;
                    esac
                fi

                for r_port in "${ports_to_check[@]}"; do
                    local target_key="${r_port}/${proto}"

                    # Проверяем наличие слушающего сокета в заранее снятом снапшоте ss
                    local matching_line=""
                    if [[ "$proto" == "tcp" ]]; then
                        matching_line=$(echo "$ss_tcp_listen" | grep -E "[:\s]${r_port}[[:space:]]" | head -n 1 || true)
                    elif [[ "$proto" == "udp" ]]; then
                        matching_line=$(echo "$ss_udp_listen" | grep -E "[:\s]${r_port}[[:space:]]" | head -n 1 || true)
                    else
                        matching_line=$(echo "$ss_tcp_listen" | grep -E "[:\s]${r_port}[[:space:]]" | head -n 1 || true)
                        [[ -z "$matching_line" ]] && matching_line=$(echo "$ss_udp_listen" | grep -E "[:\s]${r_port}[[:space:]]" | head -n 1 || true)
                    fi

                    if [[ -z "$matching_line" ]]; then
                        # Служба не запущена — «мёртвое» правило в UFW
                        local already_warned=0
                        for dt in "${warned_dead_targets[@]}"; do
                            if [[ "$dt" == "$target_key" ]]; then
                                already_warned=1
                                break
                            fi
                        done
                        if [[ $already_warned -eq 0 ]]; then
                            warned_dead_targets+=("$target_key")
                            warn "«Мёртвое» правило в UFW: порт ${r_port}/${proto} разрешён, но служба не запущена."
                            info "Рекомендация: если порт не нужен, удалите правило: sudo ufw delete allow ${norm_target}"
                        fi
                    elif [[ $is_public -eq 1 ]]; then
                        # Порт слушается и открыт для всех (Anywhere). Проверяем авторизацию.
                        local is_authorized=0
                        for sp in "${live_ssh_ports[@]}"; do
                            if [[ "$r_port" == "$sp" && ("$proto" == "tcp" || "$proto" == "any") ]]; then
                                is_authorized=1
                                break
                            fi
                        done
                        if [[ ("$r_port" == "80" || "$r_port" == "443") && ("$proto" == "tcp" || "$proto" == "any") ]]; then
                            is_authorized=1
                        fi

                        if [[ $is_authorized -eq 0 ]]; then
                            local already_warned=0
                            for pt in "${warned_public_targets[@]}"; do
                                if [[ "$pt" == "$target_key" ]]; then
                                    already_warned=1
                                    break
                                fi
                            done
                            if [[ $already_warned -eq 0 ]]; then
                                warned_public_targets+=("$target_key")
                                local proc_name=""
                                proc_name=$(echo "$matching_line" | sed -E 's/.*users:\(\("([^"]+)".*/\1/' || true)
                                [[ -z "$proc_name" || "$proc_name" == "$matching_line" ]] && proc_name="не определен"
                                warn "ВНИМАНИЕ: Посторонний порт ${r_port}/${proto} (процесс: ${proc_name}) открыт для всех (Anywhere)!"
                                info "Если это сторонний сервис, убедитесь в его необходимости. Для закрытия: sudo ufw delete allow ${norm_target}"
                            fi
                        fi
                    fi
                done
            done <<< "$ufw_rules_raw"
        fi
    fi

    # 3. Чтение .env параметров
    if [[ -f "${PROJECT_DIR}/.env" ]]; then
        local domain
        domain="$(get_env_var "DOMAIN" "")"
        local bot_token
        bot_token="$(get_env_var "BOT_TOKEN" "")"

        # 4. Проверка DNS домена
        if [[ -n "$domain" ]]; then
            local dom_ip
            dom_ip=$(dig +short @8.8.8.8 "$domain" A 2>/dev/null | tail -1 || true)
            local srv_ip
            srv_ip=$(curl -4 -s --max-time 5 https://api.ipify.org 2>/dev/null || curl -4 -s --max-time 5 ifconfig.me 2>/dev/null || curl -4 -s --max-time 5 icanhazip.com 2>/dev/null || hostname -I | awk '{for(i=1;i<=NF;i++) if($i ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/) {print $i; exit}}')
            if [[ -n "$dom_ip" ]] && [[ "$dom_ip" == "$srv_ip" ]]; then
                log "DNS резолвинг домена: $domain -> $srv_ip (OK)"
            else
                warn "DNS домена: $domain указывает на '$dom_ip', IP сервера: '$srv_ip'"
            fi
        fi

        # 5. Проверка Telegram API
        if [[ -n "$bot_token" ]]; then
            local me_resp
            me_resp=$(curl -s --max-time 5 "https://api.telegram.org/bot${bot_token}/getMe" || true)
            if echo "$me_resp" | grep -q '"ok":true'; then
                local b_user
                b_user=$(echo "$me_resp" | grep -o '"username":"[^"]*' | cut -d'"' -f4)
                log "Связь с Telegram Bot API: @${b_user} (OK)"
            else
                error "Связь с Telegram Bot API нарушена (неверный токен или блокировка API)."
                has_errors=1
            fi
        fi

        # 5.1 Проверка настроек Google Drive бэкапа
        local gdrive_check_enabled
        gdrive_check_enabled=$(grep -E "^GDRIVE_BACKUP_ENABLED=" "${PROJECT_DIR}/.env" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || echo "false")
        if [[ "$gdrive_check_enabled" == "true" ]]; then
            local rclone_conf="${PROJECT_DIR}/backups/rclone.conf"
            if [[ ! -f "$rclone_conf" ]]; then
                error "Google Drive бэкап включен, но файл backups/rclone.conf не найден! Запустите 'just1kbot gdrive' для настройки."
                has_errors=1
            else
                local conf_folder conf_token conf_perm conf_cid conf_csec
                conf_folder=$(grep -E '^[[:space:]]*root_folder_id[[:space:]]*=' "$rclone_conf" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || echo "")
                conf_token=$(grep -E '^[[:space:]]*token[[:space:]]*=' "$rclone_conf" 2>/dev/null || echo "")
                conf_cid=$(grep -E '^[[:space:]]*client_id[[:space:]]*=' "$rclone_conf" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || echo "")
                conf_csec=$(grep -E '^[[:space:]]*client_secret[[:space:]]*=' "$rclone_conf" 2>/dev/null | cut -d'=' -f2- | tr -d " '\"" || echo "")

                # Проверка прав доступа файла конфига (0600)
                conf_perm=$(stat -c "%a" "$rclone_conf" 2>/dev/null || stat -f "%Lp" "$rclone_conf" 2>/dev/null || echo "600")
                if [[ "$conf_perm" != "600" && "$conf_perm" != "400" ]]; then
                    warn "Файл backups/rclone.conf имеет права $conf_perm (рекомендуется 0600: выполните 'chmod 600 $rclone_conf')."
                fi

                if [[ -z "$conf_folder" ]]; then
                    error "В backups/rclone.conf не задан обязательный root_folder_id (защита корня диска)!"
                    has_errors=1
                elif [[ -z "$conf_token" ]] || ! echo "$conf_token" | grep -q "refresh_token"; then
                    error "В backups/rclone.conf отсутствует валидный OAuth токен (refresh_token)!"
                    has_errors=1
                elif [[ -z "$conf_cid" || -z "$conf_csec" ]]; then
                    warn "В backups/rclone.conf не заданы client_id/client_secret (рекомендуется для исключения сбоев обновления токенов)."
                    log "Google Drive бэкап: настроен (папка ID: $conf_folder, конфиг: backups/rclone.conf) (OK)"
                else
                    log "Google Drive бэкап: настроен (папка ID: $conf_folder, конфиг: backups/rclone.conf, права: 0600) (OK)"
                fi

                # Автономная проверка связи Google Drive API (read-only probe c явным --entrypoint rclone)
                if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1 && [[ -f "${PROJECT_DIR}/docker-compose.yml" ]]; then
                    info "Проверка связи с Google Drive API (read-only)..."
                    if docker compose --profile tools run --rm --no-deps --entrypoint rclone backup --config /backups/rclone.conf lsd gdrive: --max-depth 1 >/dev/null 2>&1; then
                        log "Google Drive API: связь и доступ к папке подтверждены (OK)"
                    else
                        error "Google Drive API: проверка связи не удалась (проверьте интернет, валидность OAuth токена и доступность папки)"
                        has_errors=1
                    fi
                fi
            fi
        fi
    fi

    # 6. Проверка здоровья контейнеров
    echo ""
    if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1 && [[ -f "${PROJECT_DIR}/docker-compose.yml" ]]; then
        docker compose ps || true
    fi
    echo ""

    if [[ "$has_errors" -ne 0 ]]; then
        return 1
    fi
    return 0
}


# --- 10. Полное удаление проекта (Uninstall) ---
cmd_uninstall() {
    local force=false
    local confirm_code=""
    local keep_backups=""
    local purge_backups=false

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --force|-f)
                force=true
                shift
                ;;
            --confirm=*)
                confirm_code="${1#*=}"
                shift
                ;;
            --confirm)
                if [[ $# -ge 2 && "$2" != --* ]]; then
                    confirm_code="$2"
                    shift 2
                else
                    shift
                fi
                ;;
            --keep-backups)
                keep_backups=true
                shift
                ;;
            --purge-backups)
                purge_backups=true
                keep_backups=false
                shift
                ;;
            --yes|-y)
                force=true
                shift
                ;;
            *)
                shift
                ;;
        esac
    done

    if [[ -z "$PROJECT_DIR" || "$PROJECT_DIR" == "/" || "$PROJECT_DIR" == "/root" || "$PROJECT_DIR" == "/home" || "$PROJECT_DIR" == "/var" || "$PROJECT_DIR" == "/usr" || "$PROJECT_DIR" == "/etc" ]]; then
        error "Критическая ошибка: недопустимый или небезопасный путь PROJECT_DIR='$PROJECT_DIR' для удаления!"
        return 1
    fi

    echo ""
    echo -e "${RED}════════════════════════════════════════════════════════════════════════════════${NC}"
    echo -e "${BOLD}${RED}🚨 ВНИМАНИЕ: ПОЛНОЕ И БЕЗВОЗВРАТНОЕ УДАЛЕНИЕ JUST1KBOT (UNINSTALL)${NC}"
    echo -e "${RED}════════════════════════════════════════════════════════════════════════════════${NC}"
    echo -e "Вы собираетесь полностью удалить Just1kBot с сервера (${BOLD}${PROJECT_DIR}${NC})."
    echo ""
    echo -e "${BOLD}Что будет остановлено и удалено без остатка:${NC}"
    echo -e "  1. ${BOLD}Docker-контейнеры:${NC} just1kbot_app, just1kbot_db, just1kbot_caddy, just1kbot_migrate, just1kbot_backup"
    echo -e "  2. ${BOLD}Docker-тома (Volumes):${NC} постоянные хранилища БД PostgreSQL и сертификаты Caddy (только проекта Just1kBot)"
    echo -e "  3. ${BOLD}Docker-сети:${NC} изолированные сети проекта (backend_net, frontend_net)"
    echo -e "  4. ${BOLD}Планировщик crontab:${NC} автозадачи резервного копирования базы данных"
    echo -e "  5. ${BOLD}Веб-сервер Nginx:${NC} виртуальные хосты /etc/nginx/sites-*/just1kbot.conf (если настраивались)"
    echo -e "  6. ${BOLD}Конфигурация ядра:${NC} /etc/sysctl.d/99-just1kbot.conf (ICMP/IPv6 hardening)"
    echo -e "  7. ${BOLD}Глобальная команда:${NC} исполняемый скрипт /usr/local/bin/just1kbot"
    echo -e "  8. ${BOLD}Временные файлы:${NC} блокировки и временные дампы /tmp/just1kbot*"
    echo -e "  9. ${BOLD}Бэкапы БД:${NC} каталог ${PROJECT_DIR}/backups (по умолчанию защищаются сохранением в /root/just1kbot_backups_saved)"
    echo -e "  10. ${BOLD}Директория проекта:${NC} ${PROJECT_DIR} (исходный код, .env с ключами, конфиги)"
    echo ""
    echo -e "${BOLD}${RED}⚠️  ВНИМАНИЕ: ВСЕ ДАННЫЕ ПОЛЬЗОВАТЕЛЕЙ, БАЛАНСЫ, ТАРИФЫ И КЛЮЧИ БУДУТ УНИЧТОЖЕНЫ!${NC}"
    echo -e "${RED}════════════════════════════════════════════════════════════════════════════════${NC}"
    echo ""

    if [[ "$confirm_code" == "DELETE" || "$confirm_code" == "УДАЛИТЬ" ]]; then
        info "Подтверждение удаления получено через аргумент командной строки (--confirm)."
    elif [[ "$force" == "true" ]]; then
        error "Для удаления с флагом --force / --yes требуется явное подтверждение: --confirm=DELETE (или --confirm=УДАЛИТЬ). Процедура прервана (Fail-Closed)."
        return 1
    else
        # Confirmation step 1
        local c1="n"
        if ! read -r -t 60 -p "Вы действительно хотите начать процедуру полного удаления Just1kBot? [y/N]: " c1; then
            echo ""
            error "В неинтерактивном режиме для удаления требуется явный флаг: --confirm=DELETE (или --confirm=УДАЛИТЬ). Процедура прервана (Fail-Closed)."
            return 1
        fi
        if [[ ! "$c1" =~ ^[Yy]$ ]]; then
            info "Удаление отменено пользователем."
            return 0
        fi

        # Backups handling prompt
        local backups_dir="${PROJECT_DIR}/backups"
        if [[ -d "$backups_dir" ]] && [[ -n "$(ls -A "$backups_dir" 2>/dev/null)" ]] && [[ -z "$keep_backups" && "$purge_backups" == "false" ]]; then
            echo ""
            echo -e "${YELLOW}Обнаружены файлы резервных копий базы данных в ${backups_dir}:${NC}"
            # shellcheck disable=SC2012
            ls -lh "$backups_dir" 2>/dev/null | head -n 10
            echo ""
            echo -e "  [${BOLD}1${NC}] ${GREEN}Сохранить бэкапы в /root/just1kbot_backups_saved перед удалением (Рекомендуется)${NC}"
            echo -e "  [${BOLD}2${NC}] ${RED}Удалить бэкапы безвозвратно вместе со всем проектом${NC}"
            local b_choice="1"
            if ! read -r -t 60 -p "Выберите действие [1/2] (по умолчанию: 1): " b_choice; then
                echo ""
                b_choice="1"
            fi
            b_choice="${b_choice:-1}"
            if [[ "$b_choice" == "2" ]]; then
                keep_backups=false
                purge_backups=true
            else
                keep_backups=true
            fi
        fi

        # Confirmation step 2 (strict keyword match)
        echo ""
        echo -e "${BOLD}${RED}ФИНАЛЬНОЕ ПОДТВЕРЖДЕНИЕ! Это действие необратимо.${NC}"
        local c2=""
        if ! read -r -t 60 -p "Для подтверждения введите заглавными буквами слово 'УДАЛИТЬ' или 'DELETE': " c2; then
            echo ""
            c2=""
        fi
        if [[ "$c2" != "DELETE" && "$c2" != "УДАЛИТЬ" ]]; then
            warn "Подтверждение не совпало (введено: '$c2'). Удаление отменено!"
            return 0
        fi
    fi

    # 1. Backups handling before directory deletion (Fail-Closed copy & verify)
    local backups_dir="${PROJECT_DIR}/backups"
    if [[ "$keep_backups" == "true" ]] || { [[ "$purge_backups" != "true" ]] && [[ -d "$backups_dir" ]] && [[ -n "$(ls -A "$backups_dir" 2>/dev/null)" ]]; }; then
        local safe_backup_dest="${JUST1KBOT_BACKUP_SAVE_DIR:-/root/just1kbot_backups_saved}"
        info "Сохранение резервных копий в $safe_backup_dest..."
        if ! (run_privileged mkdir -p "$safe_backup_dest" 2>/dev/null || mkdir -p "$safe_backup_dest" 2>/dev/null); then
            error "Не удалось создать каталог для сохранения бэкапов: $safe_backup_dest! Процедура удаления прервана (Fail-Closed)."
            return 1
        fi

        # Копируем СТРОГО без конфигов авторизации и токенов (исключение rclone и секретов до копирования)
        local find_tmp
        find_tmp=$(mktemp)
        if ! find "$backups_dir" -mindepth 1 -maxdepth 1 ! -name "*rclone*" ! -name "*gdrive*.json" ! -name "*service_account*.json" -print0 > "$find_tmp" 2>/dev/null; then
            rm -f "$find_tmp"
            error "Ошибка сканирования каталога бэкапов $backups_dir! Процедура удаления прервана (Fail-Closed)."
            return 1
        fi

        local non_secret_files=()
        while IFS= read -r -d '' f; do
            non_secret_files+=("$f")
        done < "$find_tmp"
        rm -f "$find_tmp"

        if [[ ${#non_secret_files[@]} -gt 0 ]]; then
            if ! (run_privileged cp -a "${non_secret_files[@]}" "$safe_backup_dest/" 2>/dev/null || cp -a "${non_secret_files[@]}" "$safe_backup_dest/" 2>/dev/null); then
                error "Критическая ошибка при копировании резервных копий в $safe_backup_dest! Процедура удаления прервана (Fail-Closed) во избежание потери данных."
                return 1
            fi
        fi

        local src_count dst_count
        src_count=${#non_secret_files[@]}
        dst_count=$(find "$safe_backup_dest" -mindepth 1 -maxdepth 1 2>/dev/null | wc -l)
        if [[ "$src_count" -gt "$dst_count" ]]; then
            error "Несоответствие количества сохраненных файлов резервных копий ($src_count vs $dst_count)! Процедура удаления прервана (Fail-Closed)."
            return 1
        fi

        # Строгая гарантия: rclone конфиги и любые учетные данные ни при каких условиях не должны оказаться в safe_backup_dest (включая любые подкаталоги)
        local leaked_secrets
        leaked_secrets=$(find "$safe_backup_dest" \( -name "*rclone*" -o -name "*gdrive*.json" -o -name "*service_account*.json" \) 2>/dev/null || true)
        if [[ -n "$leaked_secrets" ]]; then
            error "Критическая ошибка безопасности: обнаружены файлы конфигурации/секретов в сохраненных бэкапах! Процедура удаления прервана (Fail-Closed)."
            return 1
        fi

        run_privileged chmod 700 "$safe_backup_dest" 2>/dev/null || chmod 700 "$safe_backup_dest" 2>/dev/null || true
        log "Резервные копии сохранены и проверены в: $safe_backup_dest"
    elif [[ "$purge_backups" == "true" ]]; then
        info "Резервные копии будут удалены вместе с директорией проекта (--purge-backups)."
    fi

    local cleanup_errors=()

    # 2. Docker resources cleanup (Scoped to Just1kBot project volumes only)
    info "1/8. Остановка и удаление Docker-контейнеров, сетей и томов..."
    if command -v docker >/dev/null 2>&1; then
        if [[ -f "${PROJECT_DIR}/docker-compose.yml" ]]; then
            (cd "$PROJECT_DIR" && docker compose down -v --remove-orphans --rmi local 2>/dev/null) || \
            (cd "$PROJECT_DIR" && docker compose down -v --remove-orphans 2>/dev/null) || true
        fi
        local containers=(just1kbot_app just1kbot_db just1kbot_caddy just1kbot_migrate just1kbot_backup)
        local existing_containers
        existing_containers="$(docker ps -a --format '{{.Names}}' 2>/dev/null || true)"
        for c in "${containers[@]}"; do
            if echo "$existing_containers" | grep -qx "$c"; then
                docker rm -f "$c" 2>/dev/null || cleanup_errors+=("Не удалось удалить контейнер: $c")
            fi
        done
        local project_basename
        project_basename="$(basename "$PROJECT_DIR")"
        # Safe volume removal: ONLY delete volumes confirmed to belong to this compose project
        for v in $(docker volume ls -q 2>/dev/null || true); do
            local v_proj
            v_proj="$(docker volume inspect --format '{{ index .Labels "com.docker.compose.project" }}' "$v" 2>/dev/null || echo "")"
            if [[ "$v_proj" == "$project_basename" || "$v_proj" == "just1kbot" ]]; then
                docker volume rm -f "$v" 2>/dev/null || cleanup_errors+=("Не удалось удалить Docker volume: $v")
            fi
        done
        local networks=(
            "${project_basename}_backend_net" "${project_basename}_frontend_net" "${project_basename}_status_net" "${project_basename}_default"
            just1kbot_backend_net just1kbot_frontend_net just1kbot_status_net
        )
        for n in "${networks[@]}"; do
            if docker network inspect "$n" >/dev/null 2>&1; then
                for ep in $(docker network inspect "$n" --format '{{range .Containers}}{{.Name}} {{end}}' 2>/dev/null || true); do
                    docker network disconnect -f "$n" "$ep" 2>/dev/null || true
                done
                docker network rm "$n" 2>/dev/null || cleanup_errors+=("Не удалось удалить Docker network: $n")
            fi
        done
        # Targeted image removal (avoid global prune)
        for img in $(docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null | grep -E '^(just1kbot[-_]|just1kbot:)' || true); do
            docker rmi -f "$img" 2>/dev/null || true
        done
        log "Docker-ресурсы проекта удалены."
    fi

    # 3. Crontab cleanup (Fixed string matching to prevent regex injection)
    info "2/8. Удаление задач из планировщика crontab..."
    if crontab -l 2>/dev/null | grep -Fq "just1kbot-backup.lock" || crontab -l 2>/dev/null | grep -Fq "${PROJECT_DIR}"; then
        local current_cron updated_cron
        current_cron="$(crontab -l 2>/dev/null || true)"
        updated_cron="$(echo "$current_cron" | grep -Fv "just1kbot-backup.lock" | grep -Fv "${PROJECT_DIR}" || true)"
        if [[ -n "$(echo "$updated_cron" | tr -d '[:space:]')" ]]; then
            echo "$updated_cron" | crontab - 2>/dev/null || cleanup_errors+=("Не удалось обновить crontab")
        else
            crontab -r 2>/dev/null || true
        fi
        log "Задачи Just1kBot удалены из crontab."
    fi

    # 4. Nginx cleanup
    info "3/8. Удаление виртуальных хостов Nginx..."
    local nginx_dirs=("/etc/nginx/sites-enabled" "/etc/nginx/sites-available" "/etc/nginx/conf.d")
    local nginx_changed=false
    for nd in "${nginx_dirs[@]}"; do
        if [[ -d "$nd" ]]; then
            for conf_file in "$nd"/just1kbot*.conf; do
                if [[ -e "$conf_file" || -L "$conf_file" ]]; then
                    if ! (run_privileged rm -f "$conf_file" 2>/dev/null); then
                        cleanup_errors+=("Не удалось удалить Nginx конфиг: $conf_file")
                    else
                        nginx_changed=true
                    fi
                fi
            done
        fi
    done
    if [[ "$nginx_changed" == "true" ]]; then
        if command -v nginx >/dev/null 2>&1 && run_privileged nginx -t 2>/dev/null; then
            run_privileged systemctl reload nginx 2>/dev/null || run_privileged service nginx reload 2>/dev/null || true
            log "Виртуальный хост Nginx удален, веб-сервер перезагружен."
        fi
    fi

    # 5. Sysctl cleanup
    info "4/8. Удаление системной конфигурации sysctl и восстановление параметров сети..."
    local sysctl_file="${JUST1KBOT_SYSCTL_D_CONF:-/etc/sysctl.d/99-just1kbot.conf}"
    if [[ -f "$sysctl_file" ]]; then
        if ! (run_privileged rm -f "$sysctl_file" 2>/dev/null); then
            cleanup_errors+=("Не удалось удалить файл конфигурации $sysctl_file")
        else
            log "Конфигурация $sysctl_file удалена."
        fi
    fi
    local ufw_conf="${JUST1KBOT_UFW_SYSCTL_CONF:-/etc/ufw/sysctl.conf}"
    if [[ -f "$ufw_conf" ]]; then
        run_privileged sed -i -E '/^[#[:space:]]*net\/ipv4\/icmp_echo_ignore_all[[:space:]]*=/d' "$ufw_conf" 2>/dev/null || true
    fi
    if command -v sysctl >/dev/null 2>&1; then
        run_privileged sysctl -w net.ipv4.icmp_echo_ignore_all=0 >/dev/null 2>&1 || true
        run_privileged sysctl --system >/dev/null 2>&1 || true
    fi

    # 6. Global command wrapper cleanup
    local global_wrapper="${JUST1KBOT_GLOBAL_WRAPPER:-/usr/local/bin/just1kbot}"
    info "5/8. Удаление глобальной команды $global_wrapper..."
    if [[ -e "$global_wrapper" || -L "$global_wrapper" ]]; then
        if ! (run_privileged rm -f "$global_wrapper" 2>/dev/null); then
            cleanup_errors+=("Не удалось удалить исполняемый файл $global_wrapper")
        else
            log "Глобальная команда $global_wrapper удалена."
        fi
    fi

    # 7. Temporary files cleanup
    info "6/8. Очистка временных файлов и блокировок..."
    rm -f /tmp/just1kbot-backup.lock /tmp/just1kbot* 2>/dev/null || true

    # 8. Project directory cleanup
    info "7/8. Удаление директории проекта ($PROJECT_DIR)..."
    local target_dir="$PROJECT_DIR"
    cd /tmp || cd /
    if [[ -d "$target_dir" ]]; then
        if ! (run_privileged rm -rf "$target_dir" 2>/dev/null || rm -rf "$target_dir" 2>/dev/null); then
            cleanup_errors+=("Не удалось удалить директорию проекта: $target_dir")
        fi
    fi

    # 9. Post-Uninstall Verification & Fail-Closed Reporting
    info "8/8. Верификация чистоты системы после удаления (Post-Verification)..."
    if [[ -d "$target_dir" ]]; then
        cleanup_errors+=("Директория проекта все еще существует: $target_dir")
    fi
    if [[ -e "$global_wrapper" || -L "$global_wrapper" ]]; then
        cleanup_errors+=("Глобальная команда все еще существует: $global_wrapper")
    fi
    if [[ -f "$sysctl_file" ]]; then
        cleanup_errors+=("Файл sysctl все еще существует: $sysctl_file")
    fi
    if crontab -l 2>/dev/null | grep -Fq "just1kbot-backup.lock"; then
        cleanup_errors+=("В crontab остались записи резервного копирования Just1kBot")
    fi
    if command -v docker >/dev/null 2>&1; then
        local residual_containers
        residual_containers="$(docker ps -a --format '{{.Names}}' 2>/dev/null | grep -E '^just1kbot_' || true)"
        if [[ -n "$residual_containers" ]]; then
            cleanup_errors+=("Остались активные Docker-контейнеры: $residual_containers")
        fi
    fi

    echo ""
    if [[ ${#cleanup_errors[@]} -gt 0 ]]; then
        warn "Внимание: удаление завершено с ошибками (обнаружены остаточные ресурсы)!"
        for err in "${cleanup_errors[@]}"; do
            echo -e "  ${RED}• $err${NC}"
        done
        error "Процедура удаления завершилась со статусом FAIL-CLOSED (код 1). Устраните указанные остатки вручную."
        return 1
    fi

    log "✨ Just1kBot успешно и полностью удален с сервера без остатков (верификация пройдена)."
    exit 0
}

# --- Интерактивное меню ---
interactive_menu() {
    # Однократная best-effort проверка обновлений при входе (не в цикле).
    local _update_notice
    _update_notice="$(check_bot_update_on_entry || true)"
    while true; do
        clear
        echo -e "${BOLD}${BLUE}╔══════════════════════════════════════════════════════════════════════════════╗${NC}"
        echo -e "${BOLD}${BLUE}║                         🚀 JUST1KBOT CONTROL PANEL                           ║${NC}"
        echo -e "${BOLD}${BLUE}║                     Консоль управления Telegram-ботом                        ║${NC}"
        echo -e "${BOLD}${BLUE}╚══════════════════════════════════════════════════════════════════════════════╝${NC}"
        echo -e "  Версия: ${BOLD}$(bot_version_label)${NC}"
        if [[ -n "$_update_notice" ]]; then
            echo -e "${_update_notice}"
        fi
        echo ""
        echo -e "  [${BOLD}1${NC}] 📊 ${BOLD}Статус системы${NC} (Healthcheck контейнеров, RAM/CPU, бэкапы)"
        echo -e "  [${BOLD}2${NC}] 📜 ${BOLD}Просмотр логов${NC} (Live stream: Bot, Caddy, Postgres)"
        echo -e "  [${BOLD}3${NC}] 🔄 ${BOLD}Безопасное обновление${NC} (Auto-backup -> Git pull -> Rebuild)"
        echo -e "  [${BOLD}4${NC}] 💾 ${BOLD}Управление бэкапами${NC} (Создать бэкап сейчас / Восстановить БД)"
        echo -e "  [${BOLD}5${NC}] ⚡ ${BOLD}Перезапуск сервисов${NC} (Restart Bot / Restart All)"
        echo -e "  [${BOLD}6${NC}] 🔑 ${BOLD}Конфигурация${NC} (Редактировать .env файл с reload)"
        echo -e "  [${BOLD}7${NC}] 🩺 ${BOLD}Диагностика (Doctor)${NC} (Проверка DNS, SSL, портов и Telegram API)"
        echo -e "  [${BOLD}8${NC}] 🗑️  ${BOLD}Полное удаление${NC} (Uninstall Just1kBot с сервера)"
        echo -e "  [${BOLD}0${NC}] ❌ ${BOLD}Выход${NC}"
        echo ""
        echo -e "${CYAN}────────────────────────────────────────────────────────────────────────────────${NC}"
        read -r -p "Выберите действие [0-8]: " choice

        case "$choice" in
            1)
                cmd_status
                read -r -p "Нажмите Enter для возврата в меню..."
                ;;
            2)
                echo -e "\nВыберите сервис для просмотра логов:"
                echo "  [1] Бот (bot) [По умолчанию]"
                echo "  [2] Caddy (caddy)"
                echo "  [3] PostgreSQL (db)"
                echo "  [4] Все сервисы одновременно"
                read -r -p "Сервис [1-4]: " srv_choice
                case "$srv_choice" in
                    2) cmd_logs "caddy" ;;
                    3) cmd_logs "db" ;;
                    4) cmd_logs "all" ;;
                    *) cmd_logs "bot" ;;
                esac
                ;;
            3)
                if ! cmd_update; then
                    warn "Операция обновления остановлена."
                fi
                read -r -p "Нажмите Enter для возврата в меню..."
                ;;
            4)
                echo -e "\n[1] Создать новый зашифрованный бэкап"
                echo "[2] Восстановить базу данных из бэкапа"
                echo "[3] Настройка выгрузки в Google Drive (мастер настройки)"
                read -r -p "Выберите [1-3]: " b_action
                if [[ "$b_action" == "2" ]]; then
                    if ! cmd_restore; then
                        warn "Операция восстановления отменена или завершилась с ошибкой."
                    fi
                elif [[ "$b_action" == "3" ]]; then
                    cmd_setup_gdrive || true
                else
                    if ! cmd_backup; then
                        warn "Создание резервной копии завершилось с ошибкой."
                    fi
                fi
                read -r -p "Нажмите Enter для возврата в меню..."
                ;;
            5)
                echo -e "\n[1] Перезапустить только бота (bot)"
                echo "[2] Перезапустить все контейнеры (all)"
                echo "[3] Остановить проект"
                echo "[4] Запустить проект"
                read -r -p "Выберите [1-4]: " p_action
                case "$p_action" in
                    2) cmd_restart "all" || true ;;
                    3) cmd_stop || true ;;
                    4) cmd_start || true ;;
                    *) cmd_restart "bot" || true ;;
                esac
                read -r -p "Нажмите Enter для возврата в меню..."
                ;;
            6)
                cmd_config || true
                read -r -p "Нажмите Enter для возврата в меню..."
                ;;
            7)
                if ! cmd_doctor; then
                    warn "Диагностика выявила замечания."
                fi
                read -r -p "Нажмите Enter для возврата в меню..."
                ;;
            8|10|uninstall)
                if ! cmd_uninstall; then
                    warn "Операция удаления отменена или завершилась с ошибкой."
                fi
                read -r -p "Нажмите Enter для возврата в меню..."
                ;;
            0|q|exit)
                echo -e "\n${GREEN}До свидания!${NC}\n"
                exit 0
                ;;
            *)
                warn "Неверный выбор."
                sleep 1
                ;;
        esac
    done
}

# --- Главный диспетчер аргументов ---
main() {
    if [[ $# -eq 0 ]]; then
        interactive_menu
    else
        case "$1" in
            status|ps)
                cmd_status
                ;;
            version|--version|-v)
                echo "just1kbot $(bot_version_label)"
                ;;
            logs|log)
                cmd_logs "${2:-bot}"
                ;;
            update|pull)
                cmd_update
                ;;
            _update-post)
                cmd_update_post "${2:-}" "${3:-}" "${4:-false}"
                ;;
            backup)
                if [[ "${2:-}" == "gdrive" || "${2:-}" == "setup-gdrive" ]]; then
                    cmd_setup_gdrive
                else
                    cmd_backup
                fi
                ;;
            gdrive|setup-gdrive)
                cmd_setup_gdrive
                ;;
            restore)
                cmd_restore "${2:-}"
                ;;
            restart)
                cmd_restart "${2:-bot}"
                ;;
            start|up)
                cmd_start
                ;;
            stop|down)
                cmd_stop
                ;;
            config|env)
                cmd_config
                ;;
            doctor|check)
                cmd_doctor
                ;;
            preflight|check-env)
                cmd_preflight
                ;;
            uninstall|remove|purge)
                shift
                cmd_uninstall "$@"
                ;;
            help|-h|--help)
                echo -e "Использование: just1kbot [status|version|logs|update|preflight|backup|gdrive|restore|restart|start|stop|config|doctor|uninstall]"
                ;;
            *)
                error "Неизвестная команда: $1. Используйте 'just1kbot help'."
                ;;
        esac
    fi
}

if [[ "${BASH_SOURCE[0]:-}" == "${0:-}" || -z "${BASH_SOURCE[0]:-}" ]]; then
    main "$@"
fi
