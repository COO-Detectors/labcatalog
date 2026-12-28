#!/bin/sh
# Does nginx.conf accept the password file as coo_dataserver writes it (bcrypt, mode 0640)?
# Runs nginx in podman on 127.0.0.1:18080 for a few seconds, with a made-up user and a stand-in
# for Datasette; removes everything afterwards. Downloads the nginx image the first time.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
name=labcatalog-login-test
trap 'podman rm -f "$name" >/dev/null 2>&1; rm -rf "$tmp"' EXIT
mkdir "$tmp/auth" "$tmp/conf"
printf '%s\n' '# alice: test-password' 'alice:$2y$05$GfkN/YAg9FVhbQAAoLJRhOdfhz9orvze6/scttIpqC1k4NmO5P8mK' > "$tmp/auth/htpasswd"
chmod 0640 "$tmp/auth/htpasswd"
cp "$here/nginx.conf" "$tmp/conf/default.conf"
cat > "$tmp/conf/standin.conf" <<'CONF'
server { listen 8001; location / { return 200 "datasette got [$http_authorization]\n"; } }
CONF
podman run -d --name "$name" --userns=keep-id --user "$(id -u):$(id -g)" \
    --add-host datasette:127.0.0.1 -p 127.0.0.1:18080:8080 \
    -v "$tmp/auth:/auth:ro,z" -v "$tmp/conf:/etc/nginx/conf.d:ro,z" \
    docker.io/nginxinc/nginx-unprivileged:stable-alpine >/dev/null
url=http://127.0.0.1:18080/
i=0
until curl -s -o /dev/null "$url"; do
    i=$((i + 1)); [ $i -lt 40 ] || { podman logs "$name"; echo "FAIL nginx did not start"; exit 1; }
    sleep 0.25
done
fail=0
check() {   # what, expected status, curl options...
    what=$1 want=$2; shift 2
    got=$(curl -s -o "$tmp/body" -w '%{http_code}' "$@" "$url")
    if [ "$got" = "$want" ]; then echo "ok   $what ($got)"; else echo "FAIL $what: $got, not $want"; fail=1; fi
}
check "no password" 401
check "wrong password" 401 -u alice:nope
check "right password" 200 -u alice:test-password
if grep -qF 'datasette got []' "$tmp/body"; then echo "ok   password not passed on"; else echo "FAIL password passed on"; fail=1; fi
printf '' > "$tmp/auth/htpasswd"
check "user taken out of the file" 401 -u alice:test-password
[ $fail = 0 ] || podman logs "$name" 2>&1 | tail -5
exit $fail
