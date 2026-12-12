#!/system/bin/sh
# AutoRoot: grant adb shell (uid 2000) permanent root via Magisk policy DB.
# Runs as root (uid 0) at late_start, so magisk --sqlite is permitted.

AUTH_SQL="INSERT OR REPLACE INTO policies (uid,policy,until,logging,notification) VALUES (2000,1,0,1,1)"

# Wait until magisk daemon + policy DB are ready (max ~60s)
for i in $(seq 1 60); do
    magisk --sqlite "SELECT COUNT(*) FROM policies" >/dev/null 2>&1 && break
    sleep 1
done

# Apply the policy (allow adb shell permanently)
magisk --sqlite "$AUTH_SQL" 2>/dev/null

exit 0
