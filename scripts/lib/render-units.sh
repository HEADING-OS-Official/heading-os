#!/usr/bin/env bash
#
# render-units.sh: the shared timezone and render steps of the systemd installers.
#
# Usage, in an installer, after $WORKSPACE and $PYTHON are resolved
# (resolve-python.sh owns the interpreter):
#
#     source "$(dirname "$0")/lib/render-units.sh"
#     TZ_VALUE="$(resolve_unit_tz "$WORKSPACE" "$PYTHON")"
#     render_unit "$TEMPLATE_DIR/$unit" "$DEST_DIR/$unit" \
#         "$WORKSPACE" "$PYTHON" "$TZ_VALUE" [extra sed -e expressions...]
#
# One copy of each, sourced by every installer, because a fix that lands in some
# of N hand-written copies is this repository's commonest defect shape.

# Prints the unit timezone. An explicit HEADING_OS_TZ wins. Otherwise the
# workspace resolver answers, because HEADING_OS_TZ lives in the gitignored .env
# and nothing exports it, so an environment-only read renders UTC on a machine
# whose timezone is configured. UTC when the resolver cannot answer.
#
# The resolver runs as a MODULE from the workspace root: running the file
# directly puts scripts/utils/ on sys.path[0], where operator.py shadows the
# stdlib operator module (fatal on Python 3.12, silently fine on 3.11).
resolve_unit_tz() {
  local workspace="${1:?resolve_unit_tz needs the workspace root}"
  local python="${2-}"
  if [ -n "${HEADING_OS_TZ:-}" ]; then
    printf '%s\n' "$HEADING_OS_TZ"
    return 0
  fi
  (cd "$workspace" && "$python" -m scripts.utils.paths tz || echo UTC)
}

# Which timer renders render_unit refused, by destination path: render_unit
# records one, calendar_or_advise reads it. Declared by the first .timer render
# (render_unit), never at the top level, so that sourcing this file needs no
# bash newer than the one macOS ships: `declare -gA` needs bash 4.2, and
# scripts/utils/schedule.py sources this file for launchd too (HOS-595 review,
# round 17).

# Reads the trigger assignments of a unit file the way systemd reads them, so
# the checks below cannot disagree with systemd about which lines assign one
# (HOS-595 review, rounds 13 to 17: hand-written matchers missed `OnCalendar =`,
# an indented line, and the continuation rules). The rules, from
# systemd.syntax(5), systemd.timer(5) and config_parse() of systemd 255:
#   - a line whose first non-blank character is # or ; is a comment, and is
#     skipped inside a continuation too; an empty or blank line is not a
#     comment, so it ends a continuation (MEASURED 2026-12-11, systemd 255:
#     `OnCalendar=Mon \`, a blank line, then `07:50` is read as `Mon` and a
#     line 4 "Missing '='");
#   - a line continues on the next when it ends in an odd run of backslashes,
#     decided on the line as read (a backslash followed by a blank does not
#     continue); the last backslash is read as a space, and a continuation
#     still open at the end of the file is a line of its own;
#   - leading and trailing whitespace of the joined line is ignored; an entry
#     is key=value, whitespace around the = ignored; keys are case sensitive
#     and the triggers count only in the [Timer] section;
#   - OnCalendar= and each monotonic setting (OnActiveSec=, OnBootSec=,
#     OnStartupSec=, OnUnitActiveSec=, OnUnitInactiveSec=) may be given more
#     than once, each value appended; an empty value of any of them resets the
#     whole trigger list, calendar and monotonic alike.
# Sets ONCALENDAR_ASSIGNED to 1 when OnCalendar= is assigned at least once (an
# empty value included), else empty; ONCALENDAR_VALUES to the effective
# OnCalendar= values in order; ONCALENDAR_MONOTONIC to the number of effective
# monotonic values. Quoting and escapes are not interpreted: no template uses
# them, and every calendar expression is checked by systemd-analyze.
read_oncalendar() {
  ONCALENDAR_ASSIGNED=""
  ONCALENDAR_VALUES=()
  ONCALENDAR_MONOTONIC=0
  local raw text="" continued="" section="" trimmed tail
  while IFS= read -r raw || [[ -n "$raw" ]]; do
    trimmed="${raw#"${raw%%[![:space:]]*}"}"
    case "$trimmed" in
      '#'* | ';'*) continue ;;
    esac
    if [[ -n "$continued" ]]; then
      text+="$raw"
    else
      text="$raw"
    fi
    tail="${raw##*[!\\]}"
    if ((${#tail} % 2)); then
      text="${text%\\} "
      continued=1
      continue
    fi
    continued=""
    _oncalendar_entry "$text"
  done < "$1"
  if [[ -n "$continued" ]]; then
    _oncalendar_entry "$text"
  fi
}

# One joined line of read_oncalendar; `section` is read_oncalendar's local.
_oncalendar_entry() {
  local text="$1" key value
  text="${text#"${text%%[![:space:]]*}"}"
  text="${text%"${text##*[![:space:]]}"}"
  case "$text" in
    '['*']')
      section="${text#[}"
      section="${section%]}"
      return 0
      ;;
    *=*) ;;
    *) return 0 ;;
  esac
  [[ "$section" == Timer ]] || return 0
  key="${text%%=*}"
  key="${key%"${key##*[![:space:]]}"}"
  value="${text#*=}"
  value="${value#"${value%%[![:space:]]*}"}"
  case "$key" in
    OnCalendar | OnActiveSec | OnBootSec | OnStartupSec | OnUnitActiveSec | OnUnitInactiveSec)
      if [[ "$key" == OnCalendar ]]; then
        ONCALENDAR_ASSIGNED=1
      fi
      if [[ -z "$value" ]]; then
        ONCALENDAR_VALUES=()
        ONCALENDAR_MONOTONIC=0
      elif [[ "$key" == OnCalendar ]]; then
        ONCALENDAR_VALUES+=("$value")
      else
        ONCALENDAR_MONOTONIC=$((ONCALENDAR_MONOTONIC + 1))
      fi
      ;;
  esac
}

# Sets CALENDAR_REJECTED to every effective OnCalendar= value of a unit file
# that this systemd rejects, and CALENDAR_VERDICT to one word: `rejected` when
# there is one; `empty` when OnCalendar= is assigned and no trigger of any kind
# survives (an empty value resets the list); `none` when the file has no
# trigger at all and OnCalendar= is never assigned; else `ok` (a timer whose
# calendar list was emptied but which keeps a monotonic trigger is a monotonic
# timer, as is one that never assigns OnCalendar=).
check_calendar() {
  local cal
  read_oncalendar "$1"
  CALENDAR_REJECTED=()
  for cal in ${ONCALENDAR_VALUES[@]+"${ONCALENDAR_VALUES[@]}"}; do
    if ! systemd-analyze calendar "$cal" >/dev/null 2>&1; then
      CALENDAR_REJECTED+=("$cal")
    fi
  done
  if ((${#CALENDAR_REJECTED[@]})); then
    CALENDAR_VERDICT=rejected
  elif ((${#ONCALENDAR_VALUES[@]} || ONCALENDAR_MONOTONIC)); then
    CALENDAR_VERDICT=ok
  elif [[ -n "$ONCALENDAR_ASSIGNED" ]]; then
    CALENDAR_VERDICT=empty
  else
    CALENDAR_VERDICT=none
  fi
}

# Renders one template into one unit file, substituting {{WORKSPACE}},
# {{PYTHON}} and {{TZ}}; any further arguments are passed to sed before the
# template, for an installer with placeholders of its own. Pipe delimiters,
# because the substituted paths contain slashes.
#
# A destination ending in .timer is rendered to a temporary file beside it, and
# its OnCalendar= checked there, before it replaces the live unit. A rejected
# calendar never reaches the live path: the live unit stays as it was (or stays
# absent), the rendering is kept as <dest>.rejected (no unit suffix, so systemd
# never loads it), and calendar_or_advise reports it. Without this, a rejected
# timer sat on disk after exit 6 and the next daemon-reload by anyone (another
# installer, a reboot) loaded a timer with no trigger (HOS-595 review); any
# other destination (a .service, /dev/stdout) is written directly, as before.
render_unit() {
  local src="${1:?render_unit needs a template}"
  local dest="${2:?render_unit needs a destination}"
  local workspace="$3" python="$4" tz="$5"
  shift 5
  if [[ "$dest" != *.timer ]]; then
    sed -e "s|{{WORKSPACE}}|${workspace}|g" \
        -e "s|{{PYTHON}}|${python}|g" \
        -e "s|{{TZ}}|${tz}|g" \
        "$@" "$src" > "$dest"
    return
  fi
  # A name unique to this call, in the destination directory (so the final mv
  # is a rename on one filesystem): a fixed name let two concurrent renders of
  # one timer swap contents between the check and the move, and an unchecked
  # calendar reach the live unit (HOS-595 review, round 13); the file checked
  # is the file moved, and every failure path removes it.
  local tmp cal saved_traps target="$dest"
  # A live unit that is a symlink (`systemctl --user link` makes them) is
  # rendered onto the file it points at, as `sed > dest` wrote through the link
  # before: the move replaces the target and the link stays a link. Moving onto
  # the link itself turned it into a regular file and took its mode, 777, from
  # the link (HOS-595 review, round 26); the .rejected copy still sits beside
  # the name systemd reads.
  if [[ -L "$dest" ]] && ! target="$(readlink -f -- "$dest")"; then
    echo "render_unit: cannot resolve the symlink $dest" >&2
    return 1
  fi
  # A link onto something that is not a regular file is refused: a masked unit
  # (a link to /dev/null) failed in mktemp beside /dev/null, and as root the
  # move would have replaced /dev/null itself (HOS-602 item 2); a link whose target
  # is absent is still rendered onto that target, as before.
  if [[ -L "$dest" && -e "$target" && ! -f "$target" ]]; then
    echo "render_unit: $dest is a link to $target, which is not a regular file (a masked unit links to /dev/null); unmask it (systemctl --user unmask ${dest##*/}) and run this again" >&2
    return 1
  fi
  # An interrupt (INT, TERM, HUP) from here to the move dies of the same
  # signal, and removes the temporary file once its name is known, that is
  # from the line after mktemp on; the caller's own traps are saved and put
  # back before every return (HOS-595 review, round 24). Set before mktemp, so
  # an interrupt during it runs this handler and not the caller's alone
  # (round 28).
  saved_traps="$(trap -p INT TERM HUP)"
  _RENDER_UNIT_TMP=""
  trap '_render_unit_interrupted INT' INT
  trap '_render_unit_interrupted TERM' TERM
  trap '_render_unit_interrupted HUP' HUP
  if ! tmp="$(mktemp "${target}.rendering.XXXXXX")"; then
    echo "render_unit: cannot create a temporary file beside $target" >&2
    _render_unit_untrap "$saved_traps"
    return 1
  fi
  _RENDER_UNIT_TMP="$tmp"
  # mktemp creates 0600. The rendering gets the mode `sed > dest` gave it
  # before: the live unit's own mode when one exists (a redirect into an
  # existing file keeps its mode), else 0666 minus this shell's umask, the
  # mode a redirect creates a file with (HOS-595 review, round 25); either is
  # capped at 0644: no group or other write and no execute or special bit, so
  # a live 0600 stays 0600 and a wider one, 0777 included, becomes at most 0644
  # (HOS-595 review, round 26).
  local mode
  if [[ -e "$target" ]] && mode="$(stat -L -c '%a' -- "$target" 2>/dev/null)"; then
    mode="$(printf '%o' $((8#$mode & 8#644)))"
  else
    mode="$(printf '%o' $((0666 & ~$(umask) & 0644)))"
  fi
  # Written at 0600 and given its mode only after the write: mktemp's 0600 is
  # cut by the umask, so under one without owner write (0200, 0277) the file
  # was 0400 and the redirect failed, where `sed > dest` created and wrote it
  # (HOS-595 review, round 28).
  if ! chmod 600 "$tmp" || ! sed -e "s|{{WORKSPACE}}|${workspace}|g" \
           -e "s|{{PYTHON}}|${python}|g" \
           -e "s|{{TZ}}|${tz}|g" \
           "$@" "$src" > "$tmp" || ! chmod "$mode" "$tmp"; then
    rm -f "$tmp"
    _render_unit_untrap "$saved_traps"
    return 1
  fi
  # A timer with no trigger, or whose effective triggers are monotonic only
  # (daemon-watchdog, inference-guard, hindsight-pulse), renders as before.
  # Every effective OnCalendar= value is checked by systemd itself, and one it
  # rejects refuses the render; so does an OnCalendar= assignment that leaves
  # no trigger of any kind (HOS-595 review, rounds 14, 15 and 17).
  if ! declare -p RENDER_REJECTED_CALENDAR >/dev/null 2>&1; then
    # The one line here that needs bash 4.2; the bash macOS ships is 3.2, so it
    # is refused by name rather than failing deep inside the render. Checked
    # here and not where the file is sourced, so the launchd path, which
    # renders no .timer, still runs on 3.2 (HOS-595 review, rounds 17 and 22).
    if ((BASH_VERSINFO[0] < 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] < 2))); then
      echo "bash $BASH_VERSION is older than 4.2, which render_unit needs for a .timer: put a newer bash first on PATH (on macOS: brew install bash)" >&2
      rm -f "$tmp"
      _render_unit_untrap "$saved_traps"
      return 1
    fi
    declare -gA RENDER_REJECTED_CALENDAR=()
  fi
  check_calendar "$tmp"
  # Every verdict but ok is staged: `none` (no trigger at all, a misspelled
  # OnCalender= for one) replaced the live unit while calendar_or_advise then
  # said "Nothing was enabled" and exited 6 (HOS-595 review, round 22).
  if [[ "$CALENDAR_VERDICT" != ok ]]; then
    if ! mv -f "$tmp" "${dest}.rejected"; then
      rm -f "$tmp"
      _render_unit_untrap "$saved_traps"
      return 1
    fi
    _render_unit_untrap "$saved_traps"
    RENDER_REJECTED_CALENDAR["$dest"]="$CALENDAR_VERDICT"
    if [[ "$CALENDAR_VERDICT" == empty ]]; then
      echo "[warn] ${dest##*/}: OnCalendar= is assigned but no trigger survives (an empty value resets the list); the live unit was left as it was" >&2
    elif [[ "$CALENDAR_VERDICT" == none ]]; then
      echo "[warn] ${dest##*/}: no trigger at all (no OnCalendar= and no monotonic setting); the live unit was left as it was" >&2
    else
      for cal in "${CALENDAR_REJECTED[@]}"; do
        echo "[warn] ${dest##*/}: this systemd rejects OnCalendar=$cal; the live unit was left as it was" >&2
      done
    fi
    return 0
  fi
  # A calendar accepted now supersedes a rejection recorded for this
  # destination earlier in the same shell: the kept rendering and its record
  # go together, before the move, so calendar_or_advise never reports a
  # rejection whose .rejected file is gone (HOS-595 review, round 16). These two
  # are all the state render_unit keeps per destination.
  rm -f "${dest}.rejected"
  unset 'RENDER_REJECTED_CALENDAR[$dest]'
  if ! mv -f "$tmp" "$target"; then
    rm -f "$tmp"
    _render_unit_untrap "$saved_traps"
    return 1
  fi
  _render_unit_untrap "$saved_traps"
}

# The signal handler render_unit sets while its temporary file exists: remove
# the file, restore the default action and die of the same signal, so the
# caller sees the interrupt as before.
_render_unit_interrupted() {
  # Empty until mktemp has named the file (round 28): nothing to remove then.
  if [[ -n "${_RENDER_UNIT_TMP:-}" ]]; then
    rm -f -- "$_RENDER_UNIT_TMP"
  fi
  trap - "$1"
  kill -s "$1" "$$"
}

# Clears render_unit's traps and puts back the ones the caller had, as
# `trap -p` printed them (eval of trap -p output is how bash restores traps).
_render_unit_untrap() {
  _RENDER_UNIT_TMP=""
  trap - INT TERM HUP
  if [[ -n "$1" ]]; then
    eval "$1"
  fi
}

# Fills the array MANAGER_ENV with the NAME=value lines of the systemd user
# manager's environment that the engine reads to place its data and its tracker
# (every HEADING_OS_* and WORKSPACE_ROOT): a user unit inherits the manager's
# environment and sets its own Environment= lines over it, so these reach the
# unit's process whatever .env says (load_env only fills what is absent). For
# a preflight that runs the unit's command as the unit would. Exits 9 when the
# manager cannot be asked, or holds a value systemd printed escaped ($'...',
# for a character a shell word cannot carry), which cannot be passed on as
# written. Read-only: show-environment changes nothing.
manager_env_or_refuse() {
  MANAGER_ENV=()
  local out line
  if ! out="$(systemctl --user show-environment 2>&1)"; then
    echo "cannot read the systemd user manager's environment, which the unit inherits:" >&2
    echo "  systemctl --user show-environment: $out" >&2
    exit 9
  fi
  while IFS= read -r line; do
    case "$line" in
      HEADING_OS_*=* | WORKSPACE_ROOT=*)
        if [[ "${line#*=}" == "\$'"* ]]; then
          echo "the user manager holds ${line%%=*} in an escaped form this preflight cannot pass on:" >&2
          echo "  $line" >&2
          exit 9
        fi
        MANAGER_ENV+=("$line")
        ;;
    esac
  done <<< "$out"
}

# Exits 9 unless `systemctl --user` reaches a user manager: the question
# systemd_user_session_problem of scripts/utils/schedule.py asks, by the same
# read-only call. For a path that only needs the manager to answer, such as an
# uninstall, which reads none of its environment (manager_env_or_refuse also
# refuses an escaped HEADING_OS_* value an uninstall never uses; HOS-595
# review, round 25).
user_manager_or_refuse() {
  local out
  if ! out="$(systemctl --user show-environment 2>&1)"; then
    echo "the systemd user manager does not answer, so nothing can be uninstalled:" >&2
    echo "  systemctl --user show-environment: $out" >&2
    exit 9
  fi
}

# True when systemd reports nothing running for the unit: its ActiveState is
# inactive or failed. A unit systemd cannot load, being not-found, bad-setting
# or error, answers a stop with exit 5 and "not loaded" while nothing runs, so
# a failed stop alone does not mean a running unit, HOS-602 review 2. Every
# other state, an empty answer and a show that fails all count as running.
unit_is_down() {
  local state
  state="$(systemctl --user show -p ActiveState --value "$1" 2>/dev/null)" || return 1
  [[ "$state" == inactive || "$state" == failed ]]
}

# The checked uninstall every timer installer runs on --uninstall:
#
#     uninstall_units "$DEST_DIR" x.timer [y.timer...] -- x.service [y.service...] \
#         [-- kept.timer kept.service...]
#
# Timers before the first --, services after it, unit names relative to
# DEST_DIR. Units after a second -- are disabled (a .timer) or stopped (a
# .service), checked like the others, and their files are kept: a retired unit
# an installer leaves on disk on purpose (meeting-process, HOS-464), which the
# round 25 helper deleted (HOS-595 review, round 28); a unit counts as present
# when its file exists OR it is a symlink, dangling included, so a linked unit
# whose target is gone is still disabled (round 28); per the round 28 review,
# which read it from the systemd 255 binary (not re-measured here),
# `disable --now` does not fail when the stop it adds fails, so its exit
# answers for the disable only, and each timer is stopped again by a separate,
# checked `systemctl --user stop` (HOS-595 review, round 29).
# The user manager must answer first (user_manager_or_refuse, exit 9); each
# timer whose unit file is present is disabled, then stopped; a failure of
# either prints systemctl's answer, removes nothing, and exits 1, so the units stay
# where systemd can still be asked about them. Each service whose unit file is
# present is stopped, so a pass in flight ends too. Then every unit file goes
# but that of a service whose stop failed (HOS-602 item 3),
# with the <timer>.rejected a refused render keeps beside a timer
# (render_unit); a <timer>.d/ drop-in stays, on purpose, because the operator
# wrote it. Then one daemon-reload. A failed stop or reload is reported and
# exits 1 after the files are gone; the caller prints its [ok] only when this
# returns. Before HOS-595 review round 25 every installer carried its own copy
# with `|| true` on each step, so a disable that failed still printed [ok].
uninstall_units() {
  local dest="${1:?uninstall_units needs the unit directory}"
  shift
  local timers=() services=() kept=() unit out failed=0 seps=0
  for unit in "$@"; do
    if [[ "$unit" == -- ]]; then
      seps=$((seps + 1))
    elif ((seps == 0)); then
      timers+=("$unit")
    elif ((seps == 1)); then
      services+=("$unit")
    else
      kept+=("$unit")
    fi
  done
  user_manager_or_refuse
  for unit in ${timers[@]+"${timers[@]}"} ${kept[@]+"${kept[@]}"}; do
    [[ "$unit" == *.timer ]] || continue
    if [[ -f "$dest/$unit" || -L "$dest/$unit" ]]; then
      if ! out="$(systemctl --user disable --now "$unit" 2>&1)"; then
        echo "  [fail] systemctl --user disable --now $unit: $out" >&2
        echo "  Nothing was removed." >&2
        exit 1
      fi
      # The stop `disable --now` adds answers through no exit code; a timer
      # still running after it must not lose its file and print [ok]. A
      # failed stop of a timer with nothing running is not a failure
      # (unit_is_down, HOS-602 review 2:1).
      if ! out="$(systemctl --user stop "$unit" 2>&1)" && ! unit_is_down "$unit"; then
        echo "  [fail] systemctl --user stop $unit: $out" >&2
        echo "  Nothing was removed." >&2
        exit 1
      fi
    fi
  done
  # A service whose stop failed keeps its unit file: presence is decided from
  # the files, so a second --uninstall found none, stopped nothing and printed
  # [ok] (HOS-602 item 3); the stuck list is space-padded, not an associative
  # array, so this file still sources under bash 3.2. Only a service still
  # running is stuck: one systemd cannot load answers its stop "not loaded"
  # with nothing running, and keeping it made every --uninstall exit 1
  # (unit_is_down, HOS-602 review 2:0).
  local stuck=" "
  for unit in ${services[@]+"${services[@]}"} ${kept[@]+"${kept[@]}"}; do
    [[ "$unit" == *.service ]] || continue
    if [[ -f "$dest/$unit" || -L "$dest/$unit" ]]; then
      if ! out="$(systemctl --user stop "$unit" 2>&1)" && ! unit_is_down "$unit"; then
        echo "  [fail] systemctl --user stop $unit: $out" >&2
        failed=1
        stuck+="$unit "
      fi
    fi
  done
  for unit in ${timers[@]+"${timers[@]}"}; do
    rm -f "$dest/$unit" "$dest/$unit.rejected"
  done
  for unit in ${services[@]+"${services[@]}"}; do
    if [[ "$stuck" == *" $unit "* ]]; then
      echo "  [kept] $dest/$unit, so a later --uninstall stops it again" >&2
    else
      rm -f "$dest/$unit"
    fi
  done
  if ! out="$(systemctl --user daemon-reload 2>&1)"; then
    echo "  [fail] systemctl --user daemon-reload: $out" >&2
    failed=1
  fi
  if ((failed)); then
    echo "  The unit files were removed, except any marked [kept], but the step above failed." >&2
    exit 1
  fi
}

# Sets TOOL_PATH to the installing shell's PATH unless the caller already set
# it, then refuses a value the unit cannot carry. TOOL_PATH lands inside
# `Environment="PATH=..."` (HOS-283), where a double quote or a backslash is a
# systemd escape and `%` is a specifier; before that, `|`, `&` and `\` break the
# sed substitution itself, and a newline or carriage return breaks both. None
# occurs in a real PATH, so refuse rather than escape. Exits 7 on refusal.
tool_path_or_refuse() {
  TOOL_PATH="${TOOL_PATH:-$PATH}"
  case "$TOOL_PATH" in
    *[\"\\%\|\&]* | *$'\n'* | *$'\r'*)
      echo "TOOL_PATH contains a character the unit cannot carry (\" \\ % | & or a line break):" >&2
      echo "  $TOOL_PATH" >&2
      echo "Set TOOL_PATH=... to a value without them and re-run." >&2
      exit 7
      ;;
  esac
}

# Checks the OnCalendar= of one RENDERED timer and, when this systemd rejects
# it, prints how to finish the install by hand and exits 6. The expression is
# read from the rendered file, never restated, so the advice cannot name a time
# the timer does not carry (HOS-595 review: two installers advised 08:00 and
# 08:30 for timers that fire at 07:50).
#
#     calendar_or_advise "$DEST_DIR/x.timer" "$TZ_VALUE" [timer-to-enable...]
#
# A timer rendered by render_unit whose calendar was refused is not on the live
# path: the advice names the kept rendering (<timer>.rejected) and moves it in
# only after the drop-in exists. A timer rendered any other way is checked here,
# from the file as it is.
#
# The fix it advises is a drop-in, never an edit of the rendered unit: the drift
# check compares the unit file with its template and reads drop-ins only for a
# template line they supply, and re-running the installer re-renders the unit
# but leaves its drop-ins alone, so a drop-in survives both (an edit of the unit
# is reported as drift, and the drift check's advice, re-running the installer,
# undoes it). Then it lists everything the installer would still have done:
# the reload, enabling the named timers, and linger (development-standards:
# enable plus linger plus Persistent=true). An installer runs every other step
# (a retirement, a stale disable) BEFORE calling this, so the list is complete.
# No timers named means the installer enables none, and only the reload follows
# the drop-in (HOS-595 review, round 17). The drop-in has a name of its own,
# 50-heading-calendar.conf, so writing it replaces no override.conf an operator
# already keeps for the timer, the name systemd's own editor writes (round 18).
calendar_or_advise() {
  local timer_path="${1:?calendar_or_advise needs the rendered timer}"
  local tz="${2:?calendar_or_advise needs the timezone}"
  shift 2
  local timers=("$@")
  local cal name bare staged="" file="$timer_path" no_dropin="" lines=""
  if declare -p RENDER_REJECTED_CALENDAR >/dev/null 2>&1 \
      && [[ -n "${RENDER_REJECTED_CALENDAR[$timer_path]+x}" ]]; then
    # render_unit refused it: the live path holds the previous unit or nothing.
    staged="${timer_path}.rejected"
    file="$staged"
  fi
  check_calendar "$file"
  if [[ -z "$staged" && "$CALENDAR_VERDICT" == ok ]]; then
    # The drop-in advised below, left from a host that could not read the
    # zoned calendar: now that the unit's own calendar parses, the timer would
    # fire on both schedules (HOS-595 review, round 22). Warned, not removed:
    # the file is the operator's.
    if [[ -f "${timer_path}.d/50-heading-calendar.conf" ]]; then
      echo "[warn] ${timer_path##*/}: this systemd accepts the unit's own calendar, and ${timer_path}.d/50-heading-calendar.conf still overrides it, so the timer fires on both schedules. Remove that file, then run systemctl --user daemon-reload." >&2
    fi
    return 0
  fi
  name="${timer_path##*/}"
  case "$CALENDAR_VERDICT" in
    rejected)
      for cal in "${CALENDAR_REJECTED[@]}"; do
        echo "[warn] this systemd rejects the calendar expression of $name: $cal" >&2
      done
      ;;
    empty)
      echo "[warn] $name assigns OnCalendar= but no trigger survives (an empty value resets the list), so the timer would never fire" >&2
      ;;
    *)
      echo "[warn] $name has no trigger: no OnCalendar= line and no monotonic setting" >&2
      ;;
  esac
  if [[ -n "$staged" ]]; then
    if [[ -f "$timer_path" ]]; then
      echo "       $timer_path was left as it was; the new rendering is $staged." >&2
    else
      echo "       $name was not installed; the rendering is $staged." >&2
    fi
  fi
  if [[ "$CALENDAR_VERDICT" != rejected ]]; then
    # Nothing to strip a timezone from: no drop-in can supply a trigger the
    # template does not mean (HOS-595 review, round 17).
    echo "       No drop-in can be offered: compare the [Timer] section of the template with" >&2
    echo "       systemd.timer(5). Nothing was enabled." >&2
    exit 6
  fi
  # One drop-in line per rejected value, its timezone stripped, offered only
  # when systemd accepts every stripped value. No `OnCalendar=` reset line: an
  # empty value resets the whole trigger list, monotonic triggers included
  # (systemd.timer(5)), so it would also drop an OnStartupSec= the unit keeps,
  # while systemd already ignores the zoned value it cannot parse in the unit
  # (HOS-595 review, round 17).
  for cal in "${CALENDAR_REJECTED[@]}"; do
    if [[ "$cal" != *" $tz" ]]; then
      no_dropin="carries no timezone"
      break
    fi
    bare="${cal% "$tz"}"
    if ! systemd-analyze calendar "$bare" >/dev/null 2>&1; then
      no_dropin="is rejected even without its timezone ($bare)"
      break
    fi
    lines+=" 'OnCalendar=${bare}'"
  done
  if [[ -n "$no_dropin" ]]; then
    # A drop-in would hold an expression systemd rejects (HOS-595 review).
    echo "       The expression $cal $no_dropin, so no drop-in can be offered:" >&2
    echo "       compare its OnCalendar= line in the template with what" >&2
    echo "       'systemd-analyze calendar' accepts here. Nothing was enabled." >&2
    exit 6
  fi
  echo "       Most likely $tz is not a timezone systemd knows (timedatectl list-timezones):" >&2
  echo "       correct HEADING_OS_TZ and re-run this installer." >&2
  echo "       If the timezone is right, this systemd cannot read a timezone in a calendar:" >&2
  echo "       set the host timezone to $tz and override the calendar with a drop-in" >&2
  echo "       (neither this installer nor the drift check undoes one). It gets a file" >&2
  echo "       of its own, 50-heading-calendar.conf, so an override.conf you keep stays:" >&2
  # The drop-in goes in first and the rendering after it, so no reload can load
  # the rendering without the override.
  echo "         mkdir -p \"${timer_path}.d\"" >&2
  echo "         printf '%s\\n' '[Timer]'${lines} > \"${timer_path}.d/50-heading-calendar.conf\"" >&2
  if [[ -n "$staged" ]]; then
    # Onto the file a linked unit points at, as render_unit moves it: a move
    # onto the link would replace it with a plain file (HOS-595 review, round
    # 28); a link that cannot be resolved falls back to the path itself.
    local move_to="$timer_path"
    if [[ -L "$timer_path" ]]; then
      move_to="$(readlink -f -- "$timer_path")" || move_to="$timer_path"
    fi
    echo "         mv \"$staged\" \"$move_to\"" >&2
  fi
  echo "       then finish what this installer would have done:" >&2
  echo "         systemctl --user daemon-reload" >&2
  if ((${#timers[@]})); then
    echo "         systemctl --user enable --now ${timers[*]}" >&2
    echo "         loginctl enable-linger \"\$USER\"" >&2
  else
    echo "       (this installer enables no timer, so nothing else is left to do)" >&2
  fi
  echo "       Re-running this installer stops here again while systemd rejects the expression." >&2
  exit 6
}
