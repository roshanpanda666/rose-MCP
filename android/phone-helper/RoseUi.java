// ROSE phone screen reader: a long-lived on-device process that keeps one UiAutomation connection open and
// dumps the active window's accessibility tree on request.
//
// Why: `uiautomator dump` boots a fresh VM, reconnects UiAutomation and then waits up to 10 s for the UI to go
// idle on every call (measured 4.6-12.4 s on an idle launcher). This process pays the start-up once and does not
// wait for idle unless asked, so a read costs ~0.1-0.3 s.
//
// Run (ROSE does this over one persistent `adb shell`):
//   CLASSPATH=/data/local/tmp/rose-ui.dex app_process /system/bin RoseUi
// Protocol: one command per stdin line, each answer ends with a line holding only END_MARK.
//   ping          -> "pong"
//   dump [settle|idle] -> uiautomator-compatible XML of the active window. settle: first wait for 150 ms of quiet
//                    (max 800 ms); idle: 600 ms of quiet (max 3 s), for flows that must not act on the screen
//                    that was there before (uiautomator dump itself waits for 1 s of quiet, max 10 s)
//   sig [settle|idle] -> "<package>\t<hash>": foreground app and a hash of the visible labels + bounds, so ROSE can
//                    tell "the screen changed" without moving (or showing) the screen's text
//   quit          -> exits
// Read-only: it never performs actions, so every tap/type still goes through ROSE's guarded tools.
// Build: scripts/build_phone_helper.sh

import android.accessibilityservice.AccessibilityServiceInfo;
import android.app.UiAutomation;
import android.graphics.Rect;
import android.os.HandlerThread;
import android.os.Looper;
import android.view.accessibility.AccessibilityNodeInfo;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.Method;

public class RoseUi {
    static final String END_MARK = "\u0001ROSE_END";
    static UiAutomation automation;

    public static void main(String[] args) throws Exception {
        // Same set-up as uiautomator's UiAutomationShellWrapper.connect(), but connect(flags) with
        // FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES: the plain connect() mutes the phone's accessibility services
        // (KDE Connect, password managers, TalkBack) for as long as the connection lives, and this one lives long.
        HandlerThread thread = new HandlerThread("RoseUi");
        thread.start();
        Looper.prepareMainLooper();
        Class<?> connCls = Class.forName("android.app.UiAutomationConnection");
        Class<?> iconnCls = Class.forName("android.app.IUiAutomationConnection");
        Object conn = connCls.getDeclaredConstructor().newInstance();
        Constructor<UiAutomation> ctor = UiAutomation.class.getDeclaredConstructor(Looper.class, iconnCls);
        ctor.setAccessible(true);
        UiAutomation ua = ctor.newInstance(thread.getLooper(), conn);
        Method connect = UiAutomation.class.getDeclaredMethod("connect", int.class);
        connect.setAccessible(true);
        connect.invoke(ua, UiAutomation.FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES);
        AccessibilityServiceInfo info = ua.getServiceInfo();  // full tree, like uiautomator dump (not compressed)
        info.flags |= AccessibilityServiceInfo.FLAG_INCLUDE_NOT_IMPORTANT_VIEWS;
        ua.setServiceInfo(info);
        automation = ua;

        PrintStream out = new PrintStream(System.out, false, "UTF-8");
        out.println("ready");
        out.println(END_MARK);
        out.flush();
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in, "UTF-8"));
        String line;
        while ((line = in.readLine()) != null) {
            line = line.trim();
            try {
                if (line.equals("quit")) {
                    break;
                } else if (line.equals("ping")) {
                    out.println("pong");
                } else if (line.startsWith("dump") || line.startsWith("sig")) {
                    if (line.endsWith(" settle") || line.endsWith(" idle")) {
                        boolean strict = line.endsWith(" idle");
                        try {
                            automation.waitForIdle(strict ? 600L : 150L, strict ? 3000L : 800L);
                        } catch (Exception ignored) {
                            // still animating: read what is there
                        }
                    }
                    if (line.startsWith("sig")) {
                        AccessibilityNodeInfo root = root();
                        long[] h = {1125899906842597L};
                        sig(root, h, 0);
                        out.println(root.getPackageName() + "\t" + Long.toHexString(h[0]));
                    } else {
                        out.print(dump());
                    }
                } else {
                    out.println("ERROR unknown command");
                }
            } catch (Throwable t) {
                out.println("ERROR " + t);
            }
            out.println(END_MARK);
            out.flush();
        }
        try {
            UiAutomation.class.getDeclaredMethod("disconnect").invoke(ua);  // hidden API
        } catch (Exception ignored) {
        }
        System.exit(0);
    }

    static AccessibilityNodeInfo root() throws Exception {
        AccessibilityNodeInfo root = null;
        for (int i = 0; i < 10 && root == null; i++) {  // null for a moment while windows change
            root = automation.getRootInActiveWindow();
            if (root == null) Thread.sleep(50);
        }
        if (root == null) throw new IllegalStateException("no active window");
        return root;
    }

    static void sig(AccessibilityNodeInfo n, long[] h, int depth) {
        if (depth > 60) return;
        Rect r = new Rect();
        n.getBoundsInScreen(r);
        h[0] = 31 * h[0] + String.valueOf(n.getText()).hashCode();
        h[0] = 31 * h[0] + String.valueOf(n.getContentDescription()).hashCode();
        h[0] = 31 * h[0] + r.hashCode();
        for (int i = 0; i < n.getChildCount(); i++) {
            AccessibilityNodeInfo c = n.getChild(i);
            if (c != null && c.isVisibleToUser()) sig(c, h, depth + 1);
        }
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
                        if (ch >= 0x20 || ch == 0x9) sb.append(ch);  // XML 1.0 forbids other control chars
                }
            }
        }
        sb.append('"');
    }
}
