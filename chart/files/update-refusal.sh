# What the post-upgrade Job says when the API server REFUSES a write. Shell functions only, for busybox sh: the Job
# includes this file in its script, and .github/scripts/check-update-refusal.py runs it. The caller sets NS, NOTE and
# VER and defines say(). The text never carries a value: the server's messages can quote the refused one, so only field
# paths and the kind of refusal are taken from them.
REFUSED_EXIT=42

# is_refusal <stderr file>: the same request would be refused again. Anything else (no connection, conflict, timeout,
# 404 or "no matches for kind" while a version is not served yet) is tried again.
is_refusal() {
  grep -qE ' is invalid:|\(Forbidden\)| is forbidden:|\(BadRequest\)|strict decoding error|admission webhook "[^"]*" denied the request' "$1"
}

# blank <stderr file>: the message on one line with everything that can carry a value taken out, at most 300
# characters. The Job's log goes to the log store and the server can quote what it refused: quoted strings, everything
# after "Invalid value:" (and after a webhook's "denied the request:", free text), every {...} and [...] body, and the
# rest of the line after a quote or bracket that does not close.
blank() {
  tr '\r\n\t' '   ' < "$1" | sed -E \
    -e 's/\\./_/g' \
    -e 's/(Invalid value|Unsupported value|Duplicate value|denied the request|denied request):.*/\1: <removed>/' \
    -e 's/"[^"]*"/<removed>/g' \
    -e "s/'[^']*'/<removed>/g" \
    -e 's/`[^`]*`/<removed>/g' \
    -e "s/[\"'\`].*/<removed>/" \
    -e ':a' -e 's/\{[^{}]*\}|\[[^][]*\]/<removed>/' -e 'ta' \
    -e 's/[][{}].*/<removed>/' \
    | cut -c1-300
}

# error_class <stderr file>
error_class() {
  if grep -qE 'denied the request|denied request' "$1"; then echo "denied by an admission webhook or policy"
  elif grep -qE ' is invalid:|\(Invalid\)' "$1"; then echo "Invalid, HTTP 422"
  elif grep -qE '\(Forbidden\)| is forbidden:' "$1"; then echo "Forbidden, HTTP 403"
  elif grep -qE '\(BadRequest\)|strict decoding error' "$1"; then echo "BadRequest, HTTP 400"
  else
    c=$(sed -nE 's/^Error from server \(([A-Za-z]+)\).*/\1/p' "$1" | head -n 1)
    echo "${c:-no class given}"
  fi
}

show() { [ ! -s "$1" ] || say "server: $(error_class "$1"): $(blank "$1")"; }

# refusal_reason <stderr file>: "path: kind" for up to three fields, at most 200 characters; empty when in doubt.
refusal_reason() {
  field='spec(\.[A-Za-z][A-Za-z0-9_-]{0,62}|\[[0-9]{1,4}\])+'
  kind='Invalid value|Unsupported value|Required value|Forbidden|Duplicate value|Too long|Too many'
  {
    sed -nE "s/^(\* |(The )?[A-Za-z]+(\.[a-z.]+)? \"[a-z0-9.-]+\" is invalid: )?($field): ($kind).*/\4: \6/p" "$1"
    grep -oE "unknown field \"$field\"" "$1" | sed -E 's/^unknown field "(.*)"$/\1: unknown field/'
  } | sed 's/: Invalid value$/: invalid value/; s/: Unsupported value$/: unsupported value/; s/: Required value$/: required value/; s/: Forbidden$/: forbidden/; s/: Duplicate value$/: duplicate value/; s/: Too long$/: too long/; s/: Too many$/: too many/' \
    | awk '!seen[$0]++' | head -n 3 | tr '\n' ';' | sed 's/;$//; s/;/; /g' | cut -c1-200
}

refusal_message() {
  r=$(refusal_reason "$1")
  [ -n "$r" ] || r="see the log of Job installer-self-instance in $NS"
  echo "the API server refused the change: $r; correct the values, then upgrade again"
}

# note <annotation>: write it on the Installer object, always through a NAMED version. Without one, kubectl takes the
# group's preferred version, which for names like v0-3-1080 is the alphabetically smaller one that is served: right after
# an upgrade that is still the OLD version. The version of every write is stamped on the object, so such a write moves
# the object back to the old version, which then cannot be retired, and the next upgrade waits for it for ever.
# The version is NOTE_VERSION if the caller knows it, else the one the definition reports. If there is none, or it is not
# served, there is no note: the note is a convenience, the version is not. Returns 1 when something cannot be READ (that
# is not the same as absent: the caller tries again) or the write fails.
note() {
  v=${NOTE_VERSION:-}
  if [ -z "$v" ]; then
    v=$(kubectl get compositiondefinitions.core.krateo.io installer -n "$NS" --ignore-not-found -o jsonpath='{.status.apiVersion}') || return 1
    case "$v" in composition.krateo.io/v*) v=${v#*/} ;; *) v="" ;; esac
  fi
  served=$(kubectl get crd installers.composition.krateo.io --ignore-not-found -o jsonpath='{range .spec.versions[?(@.served==true)]}{.name}{"\n"}{end}') || return 1
  if [ -z "$v" ] || ! printf '%s\n' "$served" | grep -qxF "$v"; then
    say "no note on the Installer object: its definition names no version that is served"
    return 0
  fi
  kubectl annotate "installers.$v.composition.krateo.io" installer -n "$NS" --overwrite "$1" >/dev/null
}

# write <command...>: run a write. A refusal puts the reason on the Installer object, says it as the last line of the
# log and ends the Job at once (podFailurePolicy). Anything else is tried again IN THIS POD, so that the Job normally
# has one pod and `kubectl logs job/...` shows its whole story; after TRIES attempts it returns 1 and the Job retries.
# What the server said is never printed as it came: only through blank(), and not at all when the refused field can be
# named.
write() {
  n=0
  while :; do
    if "$@" 2>/tmp/write.err; then show /tmp/write.err; return 0; fi
    if is_refusal /tmp/write.err; then break; fi
    show /tmp/write.err
    n=$((n + 1))
    [ "$n" -lt "${TRIES:-30}" ] || return 1
    say "not accepted yet, trying again in ${PAUSE:-10}s"
    sleep "${PAUSE:-10}"
  done
  [ -n "$(refusal_reason /tmp/write.err)" ] || show /tmp/write.err
  msg=$(refusal_message /tmp/write.err)
  note "$NOTE=$VER: $msg" 2>/dev/null \
    || say "the note could not be written on the Installer object"
  say "$msg"
  exit $REFUSED_EXIT
}
