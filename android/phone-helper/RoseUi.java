// ROSE phone helper: one long-lived on-device process for reading the screen and tapping it.
//
// Why: `uiautomator dump` boots a fresh VM, reconnects UiAutomation and waits for 1 s of quiet on every call
// (~2.3 s), and every `adb shell input ...` is a new adb session. This process pays the start-up once, so a screen
// read or a tap costs about one network round trip plus the work itself.
//
// Run (rose/phone_fast.py does this over one kept-open `adb shell -T`; there is no socket and no open port):
//   CLASSPATH=/data/local/tmp/rose-ui-<hash>.dex app_process /system/bin --nice-name=rose-phone-ui RoseUi
// Protocol: one command per stdin line. Each answer is "<STATUS> <n>\n" followed by n payload bytes.
// STATUS: OK, ERR (payload: why), LOCKED (keyguard is up, nothing was done), STALE (the element is gone or moved,
// nothing was tapped), BUSY (another uiautomator is connected).
//   ping                                 -> pong
//   awake                                -> wake key + lock check
//   ui <wake> <quiet> <max> <after> <wait> <acted>
//        wake=1: wake key + lock check first. after>=0: first wait (max <wait> ms) until the screen has changed
//        since read number <after>. Then wait until the screen has been quiet for <quiet> ms (max <max> ms).
//        acted>=0: ROSE did something by another route (am start, a swipe) that many ms ago: counts as a change.
//        -> "<change counter>\t<quiet reached 0|1>\n" + uiautomator-compatible XML of the active window
//   settle <quiet> <max> <acted>         -> waits like ui, reads nothing -> "0|1"
//   tap <x> <y>                          -> taps
//   tapnode <x> <y> <base64 label>       -> taps only if an element with exactly this text or description is still
//                                           centred there, else STALE
//   key <code>                           -> key press
//   shot <max side> <jpeg quality>       -> "<full w> <full h>\n" + JPEG
//   release                              -> lets go of UiAutomation (so `uiautomator dump` can run)
//   quit
// UiAutomation is let go RELEASE_MS after the last read, so nothing can read the screen while ROSE isn't asking; the
// process exits after EXIT_MS without a command, or when the adb link closes.
// ROSE's approvals, confirm rules and element matching all run on the laptop before a command is sent.
// Build: scripts/build_phone_helper.sh

import android.system.Os;
import android.system.OsConstants;
import android.accessibilityservice.AccessibilityServiceInfo;
import android.app.UiAutomation;
import android.graphics.Bitmap;
import android.graphics.Rect;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;
import android.util.Base64;
import android.view.InputDevice;
import android.view.InputEvent;
import android.view.KeyCharacterMap;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.accessibility.AccessibilityNodeInfo;

import java.io.FileDescriptor;
import java.io.FileOutputStream;
import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.atomic.AtomicLong;

public class RoseUi {
    static final long RELEASE_MS = 5000, EXIT_MS = 60 * 60 * 1000;
    static final int MOVED_PX = 3;  // an element whose centre is further off than this has moved
    static HandlerThread thread;
    static UiAutomation automation;  // null while released
    static final AtomicLong changes = new AtomicLong();  // counted from accessibility events, only while connected
    static volatile long lastChange = 0;
    static volatile long lastCommand;
    static long lastRead;
    static Object input, windows, power;
    static Method inject, keyguardLocked, interactive;

    static class Reply extends Exception {
        final String status;

        Reply(String status, String why) {
            super(why);
            this.status = status;
        }
    }

    /** The stream for answers. Android's own libraries print to standard output too (the graphics library does on the
     *  first screenshot), which would garble an answer: whatever else prints goes to /dev/null. */
    static OutputStream answers() throws Exception {
        FileDescriptor mine = Os.dup(FileDescriptor.out);
        FileDescriptor none = Os.open("/dev/null", OsConstants.O_WRONLY, 0);
        Os.dup2(none, 1);
        Os.dup2(none, 2);
        Os.close(none);
        return new FileOutputStream(mine);
    }

    public static void main(String[] args) throws Exception {
        OutputStream out = answers();
        thread = new HandlerThread("RoseUi");
        thread.start();
        Looper.prepareMainLooper();
        Class<?> im = Class.forName("android.hardware.input.InputManagerGlobal");
        input = im.getMethod("getInstance").invoke(null);
        inject = im.getMethod("injectInputEvent", InputEvent.class, int.class);
        windows = service("window", "android.view.IWindowManager");
        keyguardLocked = windows.getClass().getMethod("isKeyguardLocked");
        power = service("power", "android.os.IPowerManager");
        interactive = power.getClass().getMethod("isInteractive");
        lastCommand = SystemClock.uptimeMillis();
        Thread idle = new Thread(RoseUi::idleLoop);
        idle.setDaemon(true);
        idle.start();

        send(out, "OK", "ready".getBytes());
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
        String line;
        while ((line = in.readLine()) != null) {
            String[] a = line.trim().split(" ");
            if (a[0].equals("quit")) break;
            String status = "OK";
            byte[] body;
            synchronized (RoseUi.class) {
                lastCommand = SystemClock.uptimeMillis();
                try {
                    body = run(a);
                } catch (Reply r) {
                    status = r.status;
                    body = r.getMessage().getBytes(StandardCharsets.UTF_8);
                } catch (Throwable t) {
                    while (t.getCause() != null) t = t.getCause();
                    status = "ERR";
                    body = String.valueOf(t).getBytes(StandardCharsets.UTF_8);
                }
                lastCommand = SystemClock.uptimeMillis();
            }
            send(out, status, body);
        }
        release();
        System.exit(0);
    }

    static void send(OutputStream out, String status, byte[] body) throws Exception {
        ByteArrayOutputStream b = new ByteArrayOutputStream(body.length + 24);  // one write: one packet if it fits
        b.write((status + " " + body.length + "\n").getBytes());
        b.write(body);
        out.write(b.toByteArray());
        out.flush();
    }

    /** zlib: a screen tree shrinks about 8 times, which saves round trips on mobile data. */
    static byte[] zip(byte[] raw) throws Exception {
        ByteArrayOutputStream b = new ByteArrayOutputStream(raw.length / 4 + 64);
        try (java.util.zip.DeflaterOutputStream z = new java.util.zip.DeflaterOutputStream(b)) {
            z.write(raw);
        }
        return b.toByteArray();
    }

    static byte[] run(String[] a) throws Exception {
        switch (a[0]) {
            case "ping":
                return "pong".getBytes();
            case "awake":
                awake();
                return new byte[0];
            case "ui": {
                if (a[1].equals("1")) awake();
                connect();
                acted(Long.parseLong(a[6]));
                long after = Long.parseLong(a[4]);
                if (after >= 0) awaitChange(after, Long.parseLong(a[5]));
                return zip(ui(Long.parseLong(a[2]), Long.parseLong(a[3])).getBytes(StandardCharsets.UTF_8));
            }
            case "settle":
                connect();
                acted(Long.parseLong(a[3]));
                return (settle(Long.parseLong(a[1]), Long.parseLong(a[2])) ? "1" : "0").getBytes();
            case "tap":
                tap(Integer.parseInt(a[1]), Integer.parseInt(a[2]));
                return new byte[0];
            case "tapnode": {
                connect();
                int x = Integer.parseInt(a[1]), y = Integer.parseInt(a[2]);
                String label = new String(Base64.decode(a[3], Base64.DEFAULT), StandardCharsets.UTF_8);
                automation.clearCache();
                if (!shown(root(), x, y, label)) throw new Reply("STALE", "the element is gone or has moved");
                tap(x, y);
                return new byte[0];
            }
            case "key":
                key(Integer.parseInt(a[1]));
                return new byte[0];
            case "shot":
                return shot(Integer.parseInt(a[1]), Integer.parseInt(a[2]));
            case "release":
                release();
                return new byte[0];
            default:
                throw new IllegalArgumentException("unknown command " + a[0]);
        }
    }

    static Object service(String name, String iface) throws Exception {
        Object b = Class.forName("android.os.ServiceManager").getMethod("getService", String.class).invoke(null, name);
        return Class.forName(iface + "$Stub").getMethod("asInterface", IBinder.class).invoke(null, b);
    }

    // ---------------- UiAutomation: connected on demand, let go when idle ----------------

    static void connect() throws Exception {
        lastRead = SystemClock.uptimeMillis();
        if (automation != null) return;
        Class<?> iconn = Class.forName("android.app.IUiAutomationConnection");
        Constructor<UiAutomation> ctor = UiAutomation.class.getDeclaredConstructor(Looper.class, iconn);
        ctor.setAccessible(true);
        // connect(flags) with FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES: the plain connect() (and `uiautomator dump`)
        // switches the phone's accessibility services (KDE Connect, password managers, TalkBack) off meanwhile.
        Method connect = UiAutomation.class.getDeclaredMethod("connect", int.class);
        connect.setAccessible(true);
        for (int i = 0; ; i++) {
            UiAutomation ua = ctor.newInstance(thread.getLooper(),
                    Class.forName("android.app.UiAutomationConnection").getDeclaredConstructor().newInstance());
            try {
                connect.invoke(ua, UiAutomation.FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES);
            } catch (Exception e) {
                if (i >= 10) throw new Reply("BUSY", "another uiautomator is using the phone");
                Thread.sleep(100);
                continue;
            }
            AccessibilityServiceInfo info = ua.getServiceInfo();  // full tree, like uiautomator dump
            info.flags |= AccessibilityServiceInfo.FLAG_INCLUDE_NOT_IMPORTANT_VIEWS;
            ua.setServiceInfo(info);
            changed();  // what happened before this moment is unknown: counts as a change
            ua.setOnAccessibilityEventListener(e -> changed());
            automation = ua;
            return;
        }
    }

    static void release() {
        if (automation == null) return;
        try {
            Method m = UiAutomation.class.getDeclaredMethod("disconnect");
            m.setAccessible(true);
            m.invoke(automation);
        } catch (Exception ignored) {
        }
        automation = null;
    }

    static void idleLoop() {
        while (true) {
            SystemClock.sleep(500);
            synchronized (RoseUi.class) {
                long now = SystemClock.uptimeMillis();
                if (automation != null && now - lastRead > RELEASE_MS) release();
                if (now - lastCommand > EXIT_MS) {
                    release();
                    System.exit(0);
                }
            }
        }
    }

    // ---------------- waiting for the screen ----------------

    static void changed() {
        changes.incrementAndGet();
        lastChange = SystemClock.uptimeMillis();
    }

    static void acted(long ago) {
        if (ago >= 0) lastChange = Math.max(lastChange, SystemClock.uptimeMillis() - ago);
    }

    static void awaitChange(long after, long wait) {
        long end = SystemClock.uptimeMillis() + wait;
        while (changes.get() == after && SystemClock.uptimeMillis() < end) SystemClock.sleep(8);
    }

    static boolean settle(long quiet, long max) {
        long end = SystemClock.uptimeMillis() + max;
        while (true) {
            long now = SystemClock.uptimeMillis(), left = quiet - (now - lastChange);
            if (left <= 0) return true;
            if (now >= end) return false;
            SystemClock.sleep(Math.max(1, Math.min(left, end - now)));
        }
    }

    // ---------------- lock, input ----------------

    static void awake() throws Exception {
        boolean on = (Boolean) interactive.invoke(power);
        key(KeyEvent.KEYCODE_WAKEUP, false);
        for (int i = 0; !on && i < 20; i++) {  // it was asleep: the keyguard state follows a moment later
            SystemClock.sleep(50);
            on = i >= 5 && (Boolean) interactive.invoke(power);
        }
        if (!on || (Boolean) keyguardLocked.invoke(windows)) throw new Reply("LOCKED", "the phone is locked");
    }

    static void send(InputEvent e) throws Exception {
        if (!(Boolean) inject.invoke(input, e, 2)) {  // 2: wait until the app has handled it, like `input tap`
            throw new IllegalStateException("Android refused the input");
        }
    }

    static void tap(int x, int y) throws Exception {
        long t = SystemClock.uptimeMillis();
        touch(t, t, MotionEvent.ACTION_DOWN, x, y, 1f);
        touch(t, SystemClock.uptimeMillis(), MotionEvent.ACTION_UP, x, y, 0f);
        changed();  // the next read waits for the app to react
    }

    static void touch(long down, long now, int action, int x, int y, float pressure) throws Exception {
        MotionEvent e = MotionEvent.obtain(down, now, action, x, y, pressure, 1f, 0, 1f, 1f, 0, 0);
        e.setSource(InputDevice.SOURCE_TOUCHSCREEN);
        send(e);
        e.recycle();
    }

    static void key(int code) throws Exception {
        key(code, true);
    }

    static void key(int code, boolean counts) throws Exception {
        long t = SystemClock.uptimeMillis();
        for (int action : new int[]{KeyEvent.ACTION_DOWN, KeyEvent.ACTION_UP}) {
            send(new KeyEvent(t, SystemClock.uptimeMillis(), action, code, 0, 0, KeyCharacterMap.VIRTUAL_KEYBOARD, 0, 0,
                    InputDevice.SOURCE_KEYBOARD));
        }
        if (counts) changed();
    }

    static byte[] shot(int side, int quality) throws Exception {
        connect();
        Bitmap hw = automation.takeScreenshot();
        if (hw == null) throw new IllegalStateException("no screenshot");
        int w = hw.getWidth(), h = hw.getHeight();
        Bitmap b = hw.copy(Bitmap.Config.ARGB_8888, false);
        float f = Math.min(1f, side / (float) Math.max(w, h));
        if (f < 1f) b = Bitmap.createScaledBitmap(b, Math.round(w * f), Math.round(h * f), true);
        ByteArrayOutputStream out = new ByteArrayOutputStream(256 * 1024);
        out.write((w + " " + h + "\n").getBytes());
        b.compress(Bitmap.CompressFormat.JPEG, quality, out);
        return out.toByteArray();
    }

    // ---------------- the screen tree ----------------

    static AccessibilityNodeInfo root() throws Exception {
        AccessibilityNodeInfo root = null;
        for (int i = 0; i < 20 && root == null; i++) {  // null for a moment while windows change
            root = automation.getRootInActiveWindow();
            if (root == null) Thread.sleep(25);
        }
        if (root == null) throw new IllegalStateException("no active window");
        return root;
    }

    /** The tree of a quiet screen. The walk overlaps the quiet time: a change during it means another walk. */
    static String ui(long quiet, long max) throws Exception {
        long end = SystemClock.uptimeMillis() + max;
        while (true) {
            if (SystemClock.uptimeMillis() - lastChange < quiet / 2) settle(quiet / 2, end - SystemClock.uptimeMillis());
            long before = changes.get();
            automation.clearCache();  // never a remembered node
            String xml = dump();
            boolean calm = settle(quiet, Math.max(0, Math.min(quiet, end - SystemClock.uptimeMillis())))
                    && changes.get() == before;
            if (calm || SystemClock.uptimeMillis() >= end) return before + "\t" + (calm ? 1 : 0) + "\n" + xml;
        }
    }

    /** The element is still centred at (x, y). Asks the app by text first (one call); the full walk only if that finds
     *  nothing there, e.g. because a parent is hidden or the app doesn't answer text searches. */
    static boolean shown(AccessibilityNodeInfo root, int x, int y, String label) {
        java.util.List<AccessibilityNodeInfo> hits = root.findAccessibilityNodeInfosByText(label);
        if (hits != null) {
            for (AccessibilityNodeInfo n : hits) {
                if (n != null && n.isVisibleToUser() && at(n, x, y, label)) return true;
            }
        }
        return there(root, x, y, label, 0);
    }

    static boolean at(AccessibilityNodeInfo n, int x, int y, String label) {
        Rect r = new Rect();
        n.getBoundsInScreen(r);
        return Math.abs((r.left + r.right) / 2 - x) <= MOVED_PX && Math.abs((r.top + r.bottom) / 2 - y) <= MOVED_PX
                && (label.equals(xmlText(n.getText())) || label.equals(xmlText(n.getContentDescription())));
    }

    static boolean there(AccessibilityNodeInfo n, int x, int y, String label, int depth) {
        if (n == null || depth > 60) return false;
        if (at(n, x, y, label)) return true;
        for (int i = 0; i < n.getChildCount(); i++) {
            AccessibilityNodeInfo c = n.getChild(i);
            if (c != null && c.isVisibleToUser() && there(c, x, y, label, depth + 1)) return true;
        }
        return false;
    }

    /** The text as the laptop sees it after the XML round trip (control characters are dropped there). */
    static String xmlText(CharSequence s) {
        if (s == null) return "";
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < s.length(); i++) {
            char ch = s.charAt(i);
            if ((ch >= 0x20 && ch < 0xFFFE) || ch == '\t' || ch == '\n' || ch == '\r') sb.append(ch);
        }
        return sb.toString();
    }

    static String dump() throws Exception {
        AccessibilityNodeInfo root = root();
        StringBuilder sb = new StringBuilder(64 * 1024);
        sb.append("<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation=\"0\">");
        node(sb, root, 0, 0);
        sb.append("</hierarchy>\n");
        return sb.toString();
    }

    static void node(StringBuilder sb, AccessibilityNodeInfo n, int index, int depth) {
        if (depth > 60) return;
        Rect r = new Rect();
        n.getBoundsInScreen(r);
        sb.append("<node index=\"").append(index).append('"');
        attr(sb, "text", n.getText());
        attr(sb, "resource-id", n.getViewIdResourceName());
        attr(sb, "class", n.getClassName());
        attr(sb, "package", n.getPackageName());
        attr(sb, "content-desc", n.getContentDescription());
        flag(sb, "checkable", n.isCheckable());  // flags only when true: ~half the bytes over Tailscale
        flag(sb, "checked", n.isChecked());
        flag(sb, "clickable", n.isClickable());
        flag(sb, "focused", n.isFocused());
        flag(sb, "scrollable", n.isScrollable());
        flag(sb, "long-clickable", n.isLongClickable());
        flag(sb, "password", n.isPassword());
        flag(sb, "selected", n.isSelected());
        if (!n.isEnabled()) sb.append(" enabled=\"false\"");
        sb.append(" bounds=\"[").append(r.left).append(',').append(r.top).append("][")
          .append(r.right).append(',').append(r.bottom).append("]\">");
        int count = n.getChildCount();
        int shown = 0;
        for (int i = 0; i < count; i++) {
            AccessibilityNodeInfo c = n.getChild(i);
            if (c == null) continue;
            if (c.isVisibleToUser()) node(sb, c, shown++, depth + 1);  // same rule as uiautomator dump
        }
        sb.append("</node>");
    }

    static void flag(StringBuilder sb, String name, boolean on) {
        if (on) sb.append(' ').append(name).append("=\"true\"");
    }

    static void attr(StringBuilder sb, String name, CharSequence value) {
        if (value == null || value.length() == 0) return;  // missing attribute reads as "" in ROSE
        sb.append(' ').append(name).append("=\"");
        if (value != null) {
            for (int i = 0; i < value.length(); i++) {
                char ch = value.charAt(i);
                switch (ch) {
                    case '&': sb.append("&amp;"); break;
                    case '<': sb.append("&lt;"); break;
                    case '>': sb.append("&gt;"); break;
                    case '"': sb.append("&quot;"); break;
                    case '\n': sb.append("&#10;"); break;
                    case '\r': sb.append("&#13;"); break;
                    case '\t': sb.append("&#9;"); break;
                    default:
                        if (ch >= 0x20 && ch < 0xFFFE) sb.append(ch);  // XML 1.0 forbids other control chars
                }
            }
        }
        sb.append('"');
    }
}
