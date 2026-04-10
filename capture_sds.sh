#!/bin/bash
# capture_sds.sh — Launch SDSApplicationServer under the USB HID intercept.
#
# Usage:
#   ./capture_sds.sh [session_label]
#
# session_label: arbitrary name that appears in the log header (default: "capture")
# The trace is written to /tmp/sds_usb_trace.log (appended).
#
# After the session, copy the log:
#   cp /tmp/sds_usb_trace.log traces/session_<label>.log
#
# Then decode it:
#   python poc8_parse_intercept.py traces/session_<label>.log

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SDS="/Applications/Suuntolink.app/Contents/Resources/app/SDSApplicationServer"
DYLIB="$SCRIPT_DIR/usb_intercept.dylib"
LABEL="${1:-capture}"

if [ ! -f "$SDS" ]; then
    echo "ERROR: SDSApplicationServer not found at $SDS"
    echo "       Is Suuntolink installed?"
    exit 1
fi

if [ ! -f "$DYLIB" ]; then
    echo "usb_intercept.dylib not found; building..."
    clang -arch x86_64 -dynamiclib \
        -o "$DYLIB" "$SCRIPT_DIR/usb_intercept.c" \
        -framework IOKit -framework CoreFoundation
    echo "Built: $DYLIB"
fi

# Kill any existing SDS
pkill -f SDSApplicationServer 2>/dev/null || true
sleep 0.5

# Mark session boundary in log
echo "" >> /tmp/sds_usb_trace.log
echo "=== Session: $LABEL  $(date '+%Y-%m-%d %H:%M:%S') ===" >> /tmp/sds_usb_trace.log

echo "Starting SDSApplicationServer under intercept..."
echo "  Trace file: /tmp/sds_usb_trace.log"
echo "  Session:    $LABEL"
echo ""
echo "  Now open Suuntolink and perform the action you want to capture."
echo "  Press Ctrl-C here when done."
echo ""

DYLD_INSERT_LIBRARIES="$DYLIB" \
    "$SDS" 9701 \
    > /tmp/sds_stdout.log 2>&1 &
SDS_PID=$!

# Tail the trace log so activity is visible
tail -f /tmp/sds_usb_trace.log &
TAIL_PID=$!

# Wait for Ctrl-C
trap "kill $TAIL_PID 2>/dev/null; pkill -f SDSApplicationServer 2>/dev/null; echo ''; echo 'Session ended. Log at /tmp/sds_usb_trace.log'; echo 'Decode with: python poc8_parse_intercept.py /tmp/sds_usb_trace.log'" INT
wait $SDS_PID 2>/dev/null || true
kill $TAIL_PID 2>/dev/null || true
