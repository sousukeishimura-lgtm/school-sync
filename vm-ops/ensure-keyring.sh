#!/usr/bin/env bash
# Source this before running agy: gives it a D-Bus session + unlocked
# gnome-keyring (Secret Service) so OAuth credentials can persist.
# Safe to source repeatedly. Keyring data lives in ~/.local/share/keyrings.
# The login keyring password is kept in ~/.config/agy-keyring-pass (0600);
# gnome-keyring refuses to create a login keyring with an empty password.
# If the password file already exists and is non-empty, it is preserved as-is;
# a random password is generated only on initial creation.
#
# Self-repair: VM replacement wipes system packages. If the keyring tools
# are missing, wait for any VM-restore apt run to release the apt lock
# (it can hold it for many minutes), reinstall, and verify. Fail loudly
# (nonzero return, message on stderr) instead of letting agy die later
# with a misleading sign-in error.

_agy_ensure_keyring() {
  local _agy_lock_file="$HOME/.cache/agy-keyring.lock"
  local _agy_locked=0
  local _agy_body_rc=0

  _agy_timeout_run() {
    local _sec="$1"
    shift
    if command -v timeout >/dev/null 2>&1; then
      timeout -k 5 "$_sec" "$@"
    elif command -v gtimeout >/dev/null 2>&1; then
      gtimeout -k 5 "$_sec" "$@"
    else
      "$@"
    fi
  }

  _agy_emit_err_tail() {
    local _label="$1" _erc="$2" _raw="${3:-}" _tail=""
    _tail="$(printf '%s' "$_raw" | tr '\r\n' '  ' | tail -c 300 | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
    if [ -n "$_tail" ]; then
      echo "ensure-keyring: ${_label} failed (rc=${_erc}): ${_tail}" >&2
    else
      echo "ensure-keyring: ${_label} failed (rc=${_erc})" >&2
    fi
  }

  _agy_ensure_keyring_body() {
  local _agy_bus_file="$HOME/.cache/agy-session-bus"
  local _agy_pass_file="$HOME/.config/agy-keyring-pass"
  local _agy_waited=0
  local _agy_try=0
  local _agy_collections=""
  local _agy_rand_pw=""

  _agy_tools_present() {
    command -v gnome-keyring-daemon >/dev/null 2>&1 \
      && command -v secret-tool >/dev/null 2>&1 \
      && command -v dbus-daemon >/dev/null 2>&1 \
      && command -v dbus-send >/dev/null 2>&1
  }

  _agy_generate_random_password() {
    if command -v python3 >/dev/null 2>&1; then
      python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")'
      return $?
    elif command -v openssl >/dev/null 2>&1; then
      openssl rand -base64 32 | tr -d '\r\n'
      return $?
    elif [ -r /dev/urandom ] && command -v od >/dev/null 2>&1; then
      head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \r\n'
      return $?
    fi
    return 1
  }

  if ! _agy_tools_present; then
    # A failed repair leaves a marker so a second sourcing in the same
    # run (cron wrapper, then stage 2) does not repeat the long apt
    # wait. AGY_KEYRING_FORCE_REPAIR=1 bypasses the marker.
    local _agy_fail_marker="$HOME/.cache/agy-keyring-repair-failed"
    if [ "${AGY_KEYRING_FORCE_REPAIR:-}" != "1" ] && [ -f "$_agy_fail_marker" ]; then
      local _agy_marker_mtime=0
      _agy_marker_mtime="$(stat -c %Y "$_agy_fail_marker" 2>/dev/null || stat -f %m "$_agy_fail_marker" 2>/dev/null || echo 0)"
      local _agy_marker_age=$(( $(date +%s) - _agy_marker_mtime ))
      if [ "$_agy_marker_age" -ge 0 ] && [ "$_agy_marker_age" -lt 1800 ]; then
        echo "ensure-keyring: keyring tools missing; repair already failed recently, skipping apt wait" >&2
        return 1
      fi
    fi
    # Wait for a concurrent apt run (VM restore replay) to finish.
    # Cap the wait so a wedged apt cannot hang the caller forever.
    while { pgrep -x apt-get >/dev/null 2>&1 || pgrep -x apt >/dev/null 2>&1 || pgrep -x dpkg >/dev/null 2>&1; } && [ "$_agy_waited" -lt 1200 ]; do
      sleep 5
      _agy_waited=$((_agy_waited + 5))
    done
    if ! _agy_tools_present; then
      # Proxy is scoped to apt only; never exported to later children.
      local _http_p="${http_proxy:-${HTTP_PROXY:-${HTTPS_PROXY:-}}}"
      local _https_p="${https_proxy:-${HTTPS_PROXY:-${HTTP_PROXY:-}}}"
      local _apt_rc=0 _apt_err="" _apt_err_file="$HOME/.cache/agy-apt-err.$$"
      mkdir -p "$HOME/.cache" 2>/dev/null || true
      (umask 077; : > "$_apt_err_file") 2>/dev/null || true
      _agy_timeout_run 300 env http_proxy="$_http_p" https_proxy="$_https_p" \
        apt-get -o DPkg::Lock::Timeout=300 -o Acquire::Retries=2 \
        -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20 \
        update -qq >/dev/null 2>"$_apt_err_file" || _apt_rc=$?
      if [ "$_apt_rc" -ne 0 ]; then
        _apt_err="$(cat "$_apt_err_file" 2>/dev/null || true)"
        _agy_emit_err_tail "apt-get update" "$_apt_rc" "$_apt_err"
      fi
      _apt_rc=0
      (umask 077; : > "$_apt_err_file") 2>/dev/null || true
      _agy_timeout_run 300 env http_proxy="$_http_p" https_proxy="$_https_p" \
        DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 \
        -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20 \
        install -y -qq gnome-keyring libsecret-tools dbus dbus-x11 \
        >/dev/null 2>"$_apt_err_file" || _apt_rc=$?
      if [ "$_apt_rc" -ne 0 ]; then
        _apt_err="$(cat "$_apt_err_file" 2>/dev/null || true)"
        _agy_emit_err_tail "apt-get install" "$_apt_rc" "$_apt_err"
      fi
      rm -f "$_apt_err_file" 2>/dev/null || true
    fi
    if ! _agy_tools_present; then
      mkdir -p "$HOME/.cache"
      touch "$_agy_fail_marker"
      echo "ensure-keyring: keyring/dbus tools missing and reinstall failed" >&2
      return 1
    fi
    rm -f "$_agy_fail_marker"
  else
    rm -f "$HOME/.cache/agy-keyring-repair-failed"
  fi

  # comm is truncated to 15 chars ("gnome-keyring-d"); pgrep -x with the
  # full name never matches, so a locked daemon would never be killed
  # and --unlock restarts would pile up without unlocking (2026-12-15).
  _agy_kill_keyring() {
    local _pids=() _p="" _i=0
    while IFS= read -r _p; do
      [ -n "$_p" ] && _pids+=("$_p")
    done < <(pgrep -x -u "$(id -u)" gnome-keyring-d 2>/dev/null || true)
    [ "${#_pids[@]}" -gt 0 ] || return 0
    kill "${_pids[@]}" 2>/dev/null || true
    while [ "$_i" -lt 5 ]; do
      pgrep -x -u "$(id -u)" gnome-keyring-d >/dev/null 2>&1 || return 0
      sleep 1; _i=$((_i + 1))
    done
    _pids=()
    while IFS= read -r _p; do
      [ -n "$_p" ] && _pids+=("$_p")
    done < <(pgrep -x -u "$(id -u)" gnome-keyring-d 2>/dev/null || true)
    [ "${#_pids[@]}" -gt 0 ] && kill -9 "${_pids[@]}" 2>/dev/null || true
  }

  _agy_bus_alive() {
    [ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ] || return 1
    dbus-send --session --reply-timeout=3000 --print-reply --dest=org.freedesktop.DBus \
      /org/freedesktop/DBus org.freedesktop.DBus.ListNames >/dev/null 2>&1
  }

  if ! _agy_bus_alive; then
    if [ -f "$_agy_bus_file" ]; then
      DBUS_SESSION_BUS_ADDRESS="$(cat "$_agy_bus_file" 2>/dev/null || true)"
      export DBUS_SESSION_BUS_ADDRESS
    fi
    if ! _agy_bus_alive; then
      mkdir -p "$HOME/.cache"
      local _dbus_rc=0 _dbus_err="" _dbus_err_file="$HOME/.cache/agy-dbus-err.$$"
      (umask 077; : > "$_dbus_err_file") 2>/dev/null || true
      DBUS_SESSION_BUS_ADDRESS="$(dbus-daemon --session --fork --print-address=1 2>"$_dbus_err_file")" || _dbus_rc=$?
      _dbus_err="$(cat "$_dbus_err_file" 2>/dev/null || true)"
      rm -f "$_dbus_err_file" 2>/dev/null || true
      export DBUS_SESSION_BUS_ADDRESS
      if [ -n "$DBUS_SESSION_BUS_ADDRESS" ]; then
        (
          umask 077
          printf '%s' "$DBUS_SESSION_BUS_ADDRESS" > "$_agy_bus_file.tmp.$$" \
            && mv -f "$_agy_bus_file.tmp.$$" "$_agy_bus_file"
        ) || rm -f "$_agy_bus_file.tmp.$$" 2>/dev/null || true
      fi
      if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] || ! _agy_bus_alive; then
        _agy_emit_err_tail "dbus-daemon" "${_dbus_rc:-1}" "${_dbus_err:-DBUS_SESSION_BUS_ADDRESS is empty or unreachable}"
        return 1
      fi
    fi
  fi

  mkdir -p "$HOME/.config"
  if [ ! -s "$_agy_pass_file" ]; then
    _agy_rand_pw="$(_agy_generate_random_password || true)"
    if [ -z "$_agy_rand_pw" ]; then
      echo "ensure-keyring: failed to generate random keyring password" >&2
      return 1
    fi
    (
      umask 077
      printf '%s' "$_agy_rand_pw" > "${_agy_pass_file}.tmp.$$" \
        && mv -f "${_agy_pass_file}.tmp.$$" "$_agy_pass_file"
    ) || {
      rm -f "${_agy_pass_file}.tmp.$$" 2>/dev/null || true
      echo "ensure-keyring: failed to write keyring password file" >&2
      return 1
    }
    _agy_rand_pw=""
  fi
  chmod 600 "$_agy_pass_file" 2>/dev/null || true

  _agy_login_unlocked() {
    dbus-send --session --reply-timeout=3000 --print-reply \
      --dest=org.freedesktop.secrets /org/freedesktop/secrets/collection/login \
      org.freedesktop.DBus.Properties.Get \
      string:org.freedesktop.Secret.Collection string:Locked 2>/dev/null \
      | grep -q "boolean false"
  }

  while [ "$_agy_try" -lt 2 ]; do
    _agy_try=$((_agy_try + 1))
    _agy_collections="$(dbus-send --session --reply-timeout=3000 --print-reply \
      --dest=org.freedesktop.secrets /org/freedesktop/secrets \
      org.freedesktop.DBus.Properties.Get \
      string:org.freedesktop.Secret.Service string:Collections 2>/dev/null || true)"
    case "$_agy_collections" in
      *collection/login*)
        if _agy_login_unlocked; then
          return 0
        fi
        # A running daemon cannot be unlocked by a second --unlock
        # process; restart it via --unlock so it unlocks at startup.
        _agy_kill_keyring
        ;;
      *)
        # No login collection: a bare --start daemon cannot create one.
        # Restart via --unlock, which creates it with the stored password.
        _agy_kill_keyring
        ;;
    esac
    local _gkd_rc=0 _gkd_err="" _gkd_err_file="$HOME/.cache/agy-gkd-err.$$"
    mkdir -p "$HOME/.cache" 2>/dev/null || true
    (umask 077; : > "$_gkd_err_file") 2>/dev/null || true
    cat "$_agy_pass_file" | _agy_timeout_run 30 gnome-keyring-daemon --unlock --components=secrets >/dev/null 2>"$_gkd_err_file" || _gkd_rc=$?
    _gkd_err="$(cat "$_gkd_err_file" 2>/dev/null || true)"
    rm -f "$_gkd_err_file" 2>/dev/null || true
    if [ "$_gkd_rc" -ne 0 ]; then
      _agy_emit_err_tail "gnome-keyring-daemon --unlock" "$_gkd_rc" "$_gkd_err"
    fi
    _agy_waited=0
    while [ "$_agy_waited" -lt 10 ]; do
      if _agy_login_unlocked; then
        return 0
      fi
      sleep 1
      _agy_waited=$((_agy_waited + 1))
    done
  done

  echo "ensure-keyring: login keyring did not unlock" >&2
  return 1
  }

  if command -v flock >/dev/null 2>&1; then
    mkdir -p "$HOME/.cache" 2>/dev/null || true
    if (umask 077; : >> "$_agy_lock_file") 2>/dev/null && exec 9>"$_agy_lock_file" 2>/dev/null; then
      if flock -w "${AGY_KEYRING_LOCK_WAIT_SEC:-120}" 9; then
        _agy_locked=1
      else
        exec 9>&- 2>/dev/null || true
        echo "ensure-keyring: timed out waiting for keyring lock" >&2
        return 1
      fi
    fi
  fi

  _agy_ensure_keyring_body || _agy_body_rc=$?
  if [ "$_agy_locked" -eq 1 ]; then
    exec 9>&- 2>/dev/null || true
  fi
  return "$_agy_body_rc"
}

_agy_rc=0
_agy_ensure_keyring || _agy_rc=$?
unset -f _agy_ensure_keyring _agy_ensure_keyring_body _agy_timeout_run _agy_emit_err_tail _agy_tools_present _agy_generate_random_password _agy_kill_keyring _agy_bus_alive _agy_login_unlocked 2>/dev/null || true
return "$_agy_rc" 2>/dev/null || exit "$_agy_rc"
