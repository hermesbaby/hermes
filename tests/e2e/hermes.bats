#!/usr/bin/env bats

setup() {
    TEST_DIR="$(mktemp -d)"
    mkdir "$TEST_DIR/data"
    PORT="$(python -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
    BASE_URL="http://127.0.0.1:$PORT"
    TOKEN="hermes-e2e-test"

    env -u HERMES_TEMP_DIRECTORY \
        HERMES_BASE_DIRECTORY="$TEST_DIR/data" \
        HERMES_API_TOKEN="$TOKEN" \
        HERMES_URL_REGEX='^/deployments/' \
        python -m uvicorn hermesbaby.hermes.main:app --host 127.0.0.1 --port "$PORT" \
        >"$TEST_DIR/server.log" 2>&1 &
    SERVER_PID=$!

    for ((attempt = 0; attempt < 100; attempt++)); do
        if ! kill -0 "$SERVER_PID" 2>/dev/null; then
            break
        fi
        if grep -q "Uvicorn running on" "$TEST_DIR/server.log" &&
            curl --silent --fail --max-time 1 "$BASE_URL/health" >/dev/null; then
            return
        fi
        sleep 0.1
    done
    cat "$TEST_DIR/server.log" >&2
    return 1
}

teardown() {
    if [ -n "${SERVER_PID:-}" ]; then
        kill "$SERVER_PID" 2>/dev/null || true
        wait "$SERVER_PID" 2>/dev/null || true
    fi
    rm -rf "$TEST_DIR"
}

request() {
    curl --silent --show-error --max-time 10 \
        --output "$TEST_DIR/response.json" --write-out '%{http_code}' "$@"
}

@test "health is accessible without authentication" {
    run request "$BASE_URL/health"
    [ "$status" -eq 0 ]
    [ "$output" = "200" ]
    python -c 'import json, sys; data = json.load(open(sys.argv[1])); assert data["status"] == "ok" and data["service"] == "hermes" and data["version"]' "$TEST_DIR/response.json"
}

@test "uploads supported archives and replaces existing content" {
    mkdir "$TEST_DIR/source"
    echo "first deployment" >"$TEST_DIR/source/index.txt"
    tar -czf "$TEST_DIR/site.tar.gz" -C "$TEST_DIR/source" index.txt
    (cd "$TEST_DIR/source" && python -m zipfile -c "$TEST_DIR/site.zip" index.txt)
    (cd "$TEST_DIR/source" && python -m py7zr c "$TEST_DIR/site.7z" index.txt >/dev/null)

    for format in tar.gz zip 7z; do
        run request -X PUT -H "Authorization: $(printf '%s %s' Bearer "$TOKEN")" \
            -F "file=@$TEST_DIR/site.$format" "$BASE_URL/deployments/$format"
        [ "$status" -eq 0 ]
        [ "$output" = "200" ]
        python -c 'import json, sys; data = json.load(open(sys.argv[1])); assert data["status"] == "extracted" and data["archive_type"] == sys.argv[2]' "$TEST_DIR/response.json" "$format"
        [ "$(cat "$TEST_DIR/data/deployments/$format/index.txt")" = "first deployment" ]
    done

    echo "stale" >"$TEST_DIR/data/deployments/tar.gz/stale.txt"
    echo "updated deployment" >"$TEST_DIR/source/index.txt"
    tar -czf "$TEST_DIR/site.tar.gz" -C "$TEST_DIR/source" index.txt
    run request -X PUT -H "X-API-Token: $TOKEN" \
        -F "file=@$TEST_DIR/site.tar.gz" "$BASE_URL/deployments/tar.gz"
    [ "$status" -eq 0 ]
    [ "$output" = "200" ]
    [ "$(cat "$TEST_DIR/data/deployments/tar.gz/index.txt")" = "updated deployment" ]
    [ ! -e "$TEST_DIR/data/deployments/tar.gz/stale.txt" ]
}

@test "delete removes the deployment and empty parents" {
    mkdir -p "$TEST_DIR/data/deployments/project/version"
    echo "deployed" >"$TEST_DIR/data/deployments/project/version/index.txt"
    run request -X DELETE -H "X-API-Token: $TOKEN" "$BASE_URL/deployments/project/version"
    [ "$status" -eq 0 ]
    [ "$output" = "200" ]
    python -c 'import json, sys; data = json.load(open(sys.argv[1])); assert data["status"] == "deleted" and data["deleted_type"] == "directory"' "$TEST_DIR/response.json"
    [ ! -e "$TEST_DIR/data/deployments/project" ]
    [ -d "$TEST_DIR/data" ]

    run request -X DELETE -H "X-API-Token: $TOKEN" "$BASE_URL/deployments/project/version"
    [ "$status" -eq 0 ]
    [ "$output" = "404" ]
}

@test "write requests require a valid token and allowed URL" {
    echo "not an archive" >"$TEST_DIR/file.txt"
    run request -X PUT -F "file=@$TEST_DIR/file.txt" "$BASE_URL/deployments/site"
    [ "$status" -eq 0 ]
    [ "$output" = "401" ]
    run request -X DELETE -H "X-API-Token: wrong-token" "$BASE_URL/deployments/site"
    [ "$status" -eq 0 ]
    [ "$output" = "401" ]
    run request -X DELETE -H "X-API-Token: $TOKEN" "$BASE_URL/other/site"
    [ "$status" -eq 0 ]
    [ "$output" = "403" ]
    run request -X PUT -H "X-API-Token: $TOKEN" \
        -F "file=@$TEST_DIR/file.txt" "$BASE_URL/deployments/site"
    [ "$status" -eq 0 ]
    [ "$output" = "400" ]
    [ ! -e "$TEST_DIR/data/deployments/site" ]
}

@test "rejects archive entries that escape the deployment directory" {
    python -c 'import sys, zipfile; z = zipfile.ZipFile(sys.argv[1], "w"); z.writestr("../escaped.txt", "unsafe"); z.close()' "$TEST_DIR/unsafe.zip"
    run request -X PUT -H "X-API-Token: $TOKEN" \
        -F "file=@$TEST_DIR/unsafe.zip" "$BASE_URL/deployments/site"
    [ "$status" -eq 0 ]
    [ "$output" = "400" ]
    [ ! -e "$TEST_DIR/data/deployments/escaped.txt" ]
}
