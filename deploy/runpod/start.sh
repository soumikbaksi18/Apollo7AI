#!/usr/bin/env bash
set -euo pipefail

root_dir=/workspace/OrpheusAI
log_dir="$root_dir/logs"
frontend_origin=https://ku3ukgb58hruyr-8000.proxy.runpod.net
keyless_file="$root_dir/Frontend/.clerk/.tmp/keyless.json"
backend_env_file="$root_dir/Backend/.env"

openai_api_key=$(
    "$root_dir/.venv-backend/bin/python" -c \
        "from dotenv import dotenv_values; print(dotenv_values('$backend_env_file').get('OPENAI_API_KEY', ''))"
)
if [[ -z "$openai_api_key" ]]; then
    echo "OPENAI_API_KEY is missing from Backend/.env" >&2
    exit 1
fi

if [[ -f "$keyless_file" ]]; then
    clerk_publishable_key=$(
        /usr/local/bin/node -p "require('$keyless_file').publishableKey"
    )
    clerk_secret_key=$(
        /usr/local/bin/node -p "require('$keyless_file').secretKey"
    )
else
    clerk_publishable_key=${NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY:?}
    clerk_secret_key=${CLERK_SECRET_KEY:?}
fi

mkdir -p "$log_dir" "$root_dir/Backend/storage"

pg_ctlcluster 16 main start >/dev/null 2>&1 || true
redis-cli ping >/dev/null 2>&1 || redis-server --daemonize yes

stop_service() {
    local name=$1
    local pid_file="$log_dir/$name.pid"
    if [[ -f "$pid_file" ]]; then
        start-stop-daemon --stop --oknodo --retry TERM/10/KILL/5 \
            --pidfile "$pid_file" --remove-pidfile
    fi
}

stop_service frontend
stop_service genai
stop_service worker
stop_service backend

if [[ -f "$log_dir/nginx.pid" ]]; then
    nginx_pid=$(<"$log_dir/nginx.pid")
    nginx -s stop -c "$root_dir/deploy/runpod/nginx.conf" >/dev/null 2>&1 || true
    for _ in {1..50}; do
        kill -0 "$nginx_pid" >/dev/null 2>&1 || break
        sleep 0.1
    done
fi

start-stop-daemon --start --background --make-pidfile \
    --pidfile "$log_dir/backend.pid" \
    --chdir "$root_dir/Backend" \
    --startas /usr/bin/env \
    --output "$log_dir/backend.log" -- \
    APP_ENV=production \
    OPENAI_API_KEY="$openai_api_key" \
    CINEMATIC_MEDIA_MODE=openai \
    CINEMATIC_VIDEO_PROVIDER=sora_2_pro \
    CORS_ORIGINS="$frontend_origin,http://localhost:3000" \
    CLERK_SECRET_KEY="$clerk_secret_key" \
    "$root_dir/.venv-backend/bin/uvicorn" app.main:app \
    --host 0.0.0.0 --port 8100

start-stop-daemon --start --background --make-pidfile \
    --pidfile "$log_dir/worker.pid" \
    --chdir "$root_dir/Backend" \
    --startas /usr/bin/env \
    --output "$log_dir/worker.log" -- \
    APP_ENV=production \
    OPENAI_API_KEY="$openai_api_key" \
    CINEMATIC_MEDIA_MODE=openai \
    CINEMATIC_VIDEO_PROVIDER=sora_2_pro \
    "$root_dir/.venv-backend/bin/arq" \
    app.workers.story_tasks.WorkerSettings

start-stop-daemon --start --background --make-pidfile \
    --pidfile "$log_dir/genai.pid" \
    --chdir "$root_dir/GenAI_Microservice" \
    --startas /usr/bin/env \
    --output "$log_dir/genai.log" -- \
    OPENAI_API_KEY="$openai_api_key" \
    "$root_dir/.venv-genai/bin/uvicorn" \
    app.main:app --host 0.0.0.0 --port 8101

if [[ ! -f "$root_dir/Frontend/.next/BUILD_ID" ]]; then
    (
        cd "$root_dir/Frontend"
        NEXT_PUBLIC_API_URL=/backend \
        NEXT_PUBLIC_GENAI_URL=/genai \
        NEXT_PUBLIC_ORPHEUS_USER_ID=11111111-1111-4111-8111-111111111111 \
        NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY="$clerk_publishable_key" \
        CLERK_SECRET_KEY="$clerk_secret_key" \
        npm run build
    )
fi

start-stop-daemon --start --background --make-pidfile \
    --pidfile "$log_dir/frontend.pid" \
    --chdir "$root_dir/Frontend" \
    --startas /usr/bin/env \
    --output "$log_dir/frontend.log" -- \
    NEXT_PUBLIC_API_URL=/backend \
    NEXT_PUBLIC_GENAI_URL=/genai \
    NEXT_PUBLIC_ORPHEUS_USER_ID=11111111-1111-4111-8111-111111111111 \
    NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY="$clerk_publishable_key" \
    CLERK_SECRET_KEY="$clerk_secret_key" \
    /usr/local/bin/node node_modules/next/dist/bin/next start \
    -H 0.0.0.0 -p 3000

nginx -c "$root_dir/deploy/runpod/nginx.conf"

wait_for() {
    local url=$1
    for _ in {1..30}; do
        if curl --fail --silent --max-time 5 "$url" >/dev/null; then
            return 0
        fi
        sleep 2
    done
    return 1
}

for url in \
    http://127.0.0.1:8000/backend/health \
    http://127.0.0.1:8000/genai/health \
    http://127.0.0.1:8000/production
do
    wait_for "$url"
done

echo "OrpheusAI is ready at $frontend_origin/production"
