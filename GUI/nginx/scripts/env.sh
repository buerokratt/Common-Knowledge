#!/bin/bash
set -euo pipefail

root=/tmp/ckb-html
mkdir -p "$root"
cp -R /usr/share/nginx/html/ckb/. "$root/"

# Keep the generated directive outside the static document root.
csp_file=/tmp/ckb-csp.conf
: > "$csp_file"
if [[ -n ${REACT_APP_CSP:-} ]]; then
    # Double quotes, escapes, variable expansion and control characters are
    # not valid in the quoted nginx value used here.
    if [[ $REACT_APP_CSP == *['"$']* || $REACT_APP_CSP == *\\* || $REACT_APP_CSP == *[[:cntrl:]]* ]]; then
        echo "Invalid REACT_APP_CSP" >&2
        exit 1
    fi
    # Only nginx may supply the per-response nonce.
    csp=${REACT_APP_CSP//__STYLE_NONCE__/\$request_id}
    printf 'add_header Content-Security-Policy "%s" always;\n' "$csp" > "$csp_file"
fi

# Vite emits both {}.KEY and ({}).KEY. Encode each value as a JS string
# before escaping the replacement characters interpreted by sed.
replacements=()
for key in "${!REACT_APP_@}"; do
    [[ "$key" =~ ^REACT_APP_[A-Za-z0-9_]+$ ]] || continue
    [[ $key != REACT_APP_CSP ]] || continue
    value=${!key}
    value=${value//\\/\\\\}
    value=${value//\"/\\\"}
    value=${value//$'\n'/\\n}
    value=${value//$'\r'/\\r}
    value=$(printf '%s' "$value" | sed 's/[\\&|]/\\&/g')
    replacements+=(-e "s|{}\\.${key}\\>|\"$value\"|g" -e "s|({})\\.${key}\\>|\"$value\"|g")
done
if (( ${#replacements[@]} )); then
    shopt -s globstar nullglob
    sed -i "${replacements[@]}" "$root"/**/*.js "$root"/**/*.css
fi

if (( $# == 0 )); then
    set -- nginx -g 'daemon off;'
fi
exec "$@"
