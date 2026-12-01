#!/usr/bin/env bash
# Run in an empty private directory. Only the three digest-verified binaries are installed.
set -euo pipefail
umask 077
curl --proto '=https' --tlsv1.2 -fsSL --retry 3 \
  https://registry.npmjs.org/@supabase/cli-linux-x64/-/cli-linux-x64-3.4.0.tgz -o cli.tgz
test "$(openssl dgst -sha512 -binary cli.tgz | openssl base64 -A)" = \
  'NFfuyWBEn7Dugfk2nRSA+EwiaXM5YaKJ9OGXagOD/1hxFhh2ottUjXAHJ6ISdTYEJ7PFTrSgkq1RmUEmNX8ZeQ=='
tar -xOzf cli.tgz package/bin/supabase > supabase
curl --proto '=https' --tlsv1.2 -fsSL --retry 3 \
  https://github.com/FiloSottile/age/releases/download/v1.3.2/age-v1.3.2-linux-amd64.tar.gz -o age.tgz
echo 'cbe24006683f8eb669266162894b9a522a1af52f2665fbc63a4bb032ed26ac10  age.tgz' | sha256sum --check --status
for tool in age age-keygen; do
  tar -xOzf age.tgz "age/$tool" > "$tool"
done
chmod 700 supabase age age-keygen
test "$(./supabase --version)" = 3.4.0
test "$(./age --version)" = v1.3.2
test "$(./age-keygen --version)" = v1.3.2
rm -- cli.tgz age.tgz
