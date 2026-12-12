#!/bin/bash
CURVE="45:18 55:22 65:26 70:36 74:48"   # tempC:fan% points (holds ~4200 RPM up to 65C)
AUTO_AT=75     # >= this -> iDRAC automatic
BACK_AT=68     # leave auto once <= this
UP=5; DOWN=3; INTERVAL=5
MODE=""; CUR=25; LAST=""

set_auto() { ipmitool raw 0x30 0x30 0x01 0x01 >/dev/null 2>&1; }
set_pct()  { ipmitool raw 0x30 0x30 0x01 0x00 >/dev/null 2>&1 && \
             ipmitool raw 0x30 0x30 0x02 0xff $(printf '0x%02x' "$1") >/dev/null 2>&1; }

target_for() {
  local t=$1 pt pp prev_t="" prev_p=""
  for pair in $CURVE; do
    pt=${pair%%:*}; pp=${pair##*:}
    if [ -z "$prev_t" ]; then
      [ "$t" -le "$pt" ] && { echo "$pp"; return; }
    elif [ "$t" -le "$pt" ]; then
      echo $(( prev_p + (pp - prev_p) * (t - prev_t) / (pt - prev_t) )); return
    fi
    prev_t=$pt; prev_p=$pp
  done
  echo "$prev_p"
}

trap 'set_auto; logger -t fan-control "stopped -> auto"' EXIT
trap 'exit 0' TERM INT

while true; do
  T=$(ipmitool sdr type temperature 2>/dev/null | awk -F'|' '/^Temp/ {gsub(/[^0-9]/,"",$5); if ($5+0>m) m=$5+0} END {print m+0}')

  if [ "$T" -eq 0 ] || [ "$T" -ge $AUTO_AT ]; then
    [ "$MODE" != auto ] && { set_auto; MODE=auto; logger -t fan-control "CPU ${T}C -> iDRAC auto"; }
  elif [ "$MODE" = auto ] && [ "$T" -gt $BACK_AT ]; then
    :   # stay in auto until cooled down
  else
    [ "$MODE" = auto ] && CUR=35          # ease down from auto, no sudden drop
    TGT=$(target_for "$T")
    if   [ "$TGT" -gt "$CUR" ]; then CUR=$(( CUR + UP   > TGT ? TGT : CUR + UP ))
    elif [ "$TGT" -lt "$CUR" ]; then CUR=$(( CUR - DOWN < TGT ? TGT : CUR - DOWN )); fi
    set_pct "$CUR"
    [ "$CUR" != "$LAST" ] && logger -t fan-control "CPU ${T}C -> fan ${CUR}%"
    MODE=curve; LAST=$CUR
  fi
  sleep $INTERVAL
done