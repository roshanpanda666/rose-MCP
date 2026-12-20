// ROSE phone control helper: the few phone switches Android has no shell command for, done through the system
// services' binder interfaces as the shell user (uid 2000), the same way `cmd` tools do.
//
// Why: the flashlight, the Wi-Fi hotspot and (on Android 16) NFC have no working `cmd`/`svc` command. Tapping their quick-settings tile by label
// depends on the vendor's panel layout (the Nothing Phone (2a) panel has no "Flashlight" text in its tree, so the
// tile path failed) and costs ~2-4 s. This talks to the camera / tethering services directly: ~1 s, no UI.
//
// Run (one process per command):
//   CLASSPATH=/data/local/tmp/rose-ctl.dex app_process / RoseCtl <command>
// Commands (one result line on stdout: "OK ..." or "ERR <reason>"; always exits 0):
//   torch on|off [cameraId...]  -> "OK torch on <id>"     (tries the ids in order, default 0 then 1)
//   torch hold [cameraId...]    -> "OK torch on <id>", then stays running until killed. The camera service turns
//                                  the torch off when the client that switched it on dies, so a one-shot
//                                  "torch on" only blinks; ROSE starts this in the background and kills it for off.
//   torch pattern <ms,ms,...>   -> plays on/off durations (first is on), torch off at the end -> "OK torch pattern <n>"
//                                  (one process and one client, so the timing is exact: an adb call per flash costs ~0.4 s)
//   hotspot state               -> "OK hotspot on|off|starting|stopping|failed"
//   hotspot on|off              -> "OK hotspot on|off" or "ERR tethering error <code>"
//   nfc on|off|state            -> "OK nfc on|off"        (`cmd nfc enable-nfc` is broken on Android 16: it
//                                                          passes the NFC app's package name as the caller)
// Acts only when ROSE calls it; ROSE's guarded phone_setting tool is the only caller.
// Build: scripts/build_phone_ctl.sh

import android.os.Binder;
import android.os.IBinder;
import android.os.Parcel;

import java.lang.reflect.Array;
import java.lang.reflect.Constructor;
import java.lang.reflect.Method;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

public class RoseCtl {
    static final String SHELL_PKG = "com.android.shell";

    public static void main(String[] args) {
        try {
            System.out.println(run(args));
        } catch (Throwable t) {
            while (t.getCause() != null) {
                t = t.getCause();
            }
            System.out.println("ERR " + t.getClass().getSimpleName() + ": " + t.getMessage());
        }
        System.out.flush();
        System.exit(0);  // the result line says OK/ERR; a non-zero exit would hide it behind adb's error
    }

    static String run(String[] a) throws Exception {
        if (a.length >= 2 && a[0].equals("torch")) {
            return torch(a);
        }
        if (a.length >= 2 && a[0].equals("hotspot")) {
            return a[1].equals("state") ? "OK hotspot " + apState() : hotspot(a[1].equals("on"));
        }
        if (a.length >= 2 && a[0].equals("nfc")) {
            return nfc(a[1]);
        }
        throw new IllegalArgumentException("usage: torch on|off|hold [id...] | torch pattern ms,ms,... | hotspot on|off|state | nfc on|off|state");
    }

    static Object service(String name, String iface) throws Exception {
        Object b = Class.forName("android.os.ServiceManager").getMethod("getService", String.class).invoke(null, name);
        if (b == null) {
            throw new IllegalStateException("no " + name + " service");
        }
        return Class.forName(iface + "$Stub").getMethod("asInterface", IBinder.class).invoke(null, b);
    }

    static Method find(Object o, String name) {
        for (Method m : o.getClass().getMethods()) {
            if (m.getName().equals(name)) {
                return m;
            }
        }
        throw new IllegalStateException(name + " not available on this Android version");
    }

    // ---------------- flashlight ----------------

    static Object attribution() throws Exception {
        Class<?> c = Class.forName("android.content.AttributionSourceState");
        Object as = c.getConstructor().newInstance();
        c.getField("uid").setInt(as, android.os.Process.myUid());
        c.getField("pid").setInt(as, android.os.Process.myPid());
        c.getField("packageName").set(as, SHELL_PKG);
        try {
            c.getField("deviceId").setInt(as, 0);
        } catch (NoSuchFieldException ignored) {
            // older Android: no virtual devices
        }
        c.getField("next").set(as, Array.newInstance(c, 0));
        return as;
    }

    static String torch(String[] a) throws Exception {
        if (a[1].equals("hold")) {
            String[] onArgs = concat(new String[]{"torch", "on"}, java.util.Arrays.copyOfRange(a, 2, a.length));
            System.out.println(torch(onArgs));  // throws (-> "ERR ...", exit) if the torch can't be switched on
            System.out.flush();
            while (true) {  // keep the binder client alive: the torch stays on until this process is killed
                Thread.sleep(60_000);
            }
        }
        if (a.length >= 3 && a[1].equals("pattern")) {
            String[] parts = a[2].split(",");
            if (parts.length > 200) {
                throw new IllegalArgumentException("pattern too long (max 200 steps)");
            }
            Object cam = service("media.camera", "android.hardware.ICameraService");
            Method m = find(cam, "setTorchMode");
            Binder client = new Binder();
            String id = setTorch(cam, m, client, true, new String[]{"0", "1"});  // first step: on, finds the id
            try {
                for (int i = 0; i < parts.length; i++) {
                    long ms = Math.max(0, Math.min(10_000, Long.parseLong(parts[i].trim())));
                    if (i > 0) {
                        setTorch(cam, m, client, i % 2 == 0, new String[]{id});
                    }
                    Thread.sleep(ms);
                }
            } finally {
                setTorch(cam, m, client, false, new String[]{id});
            }
            return "OK torch pattern " + parts.length;
        }
        boolean on = a[1].equals("on");
        Object cam = service("media.camera", "android.hardware.ICameraService");
        Method m = find(cam, "setTorchMode");
        String[] ids = a.length > 2 ? java.util.Arrays.copyOfRange(a, 2, a.length) : new String[]{"0", "1"};
        return "OK torch " + (on ? "on" : "off") + " " + setTorch(cam, m, new Binder(), on, ids);
    }

    /** Switch the torch with this client; tries the ids in order, returns the one that worked. */
    static String setTorch(Object cam, Method m, Binder client, boolean on, String[] ids) throws Exception {
        StringBuilder errors = new StringBuilder();
        for (String id : ids) {
            try {
                Class<?>[] p = m.getParameterTypes();
                if (p.length == 5) {          // Android 15+: (id, on, client, AttributionSourceState, devicePolicy)
                    m.invoke(cam, id, on, client, attribution(), 0);
                } else if (p.length == 4) {   // Android 14: (id, on, client, deviceId)
                    m.invoke(cam, id, on, client, 0);
                } else {                      // Android 10-13: (id, on, client)
                    m.invoke(cam, id, on, client);
                }
                return id;
            } catch (Exception e) {
                Throwable t = e.getCause() != null ? e.getCause() : e;
                errors.append(errors.length() > 0 ? "; " : "").append("camera ").append(id).append(": ")
                        .append(t.getMessage());
            }
        }
        throw new IllegalStateException(errors.toString());
    }

    static String[] concat(String[] x, String[] y) {
        String[] r = java.util.Arrays.copyOf(x, x.length + y.length);
        System.arraycopy(y, 0, r, x.length, y.length);
        return r;
    }

    // ---------------- NFC ----------------

    static String nfcState(Object nfc) throws Exception {
        int s = (Integer) find(nfc, "getState").invoke(nfc);  // 1 off, 2 turning on, 3 on, 4 turning off
        return s == 3 || s == 2 ? "on" : "off";
    }

    static String nfc(String what) throws Exception {
        Object nfc = service("nfc", "android.nfc.INfcAdapter");
        if (!what.equals("state")) {
            boolean on = what.equals("on");
            Method m = find(nfc, on ? "enable" : "disable");
            Class<?>[] p = m.getParameterTypes();
            Object[] args = new Object[p.length];
            for (int i = 0; i < p.length; i++) {  // enable(pkg) / disable(saveState, pkg), older: no pkg
                args[i] = p[i] == boolean.class ? Boolean.TRUE : p[i] == String.class ? SHELL_PKG : null;
            }
            Object ok = m.invoke(nfc, args);
            if (Boolean.FALSE.equals(ok)) {
                throw new IllegalStateException("NFC service refused");
            }
            for (int i = 0; i < 25 && !nfcState(nfc).equals(on ? "on" : "off"); i++) {
                Thread.sleep(200);
            }
        }
        return "OK nfc " + nfcState(nfc);
    }

    // ---------------- hotspot ----------------

    static String apState() throws Exception {
        Object wifi = service("wifi", "android.net.wifi.IWifiManager");
        int s = (Integer) find(wifi, "getWifiApEnabledState").invoke(wifi);
        switch (s) {
            case 13: return "on";
            case 12: return "starting";
            case 10: return "stopping";
            case 14: return "failed";
            default: return "off";
        }
    }

    /** An IIntResultListener the tethering service calls back with its result code. */
    static class Result extends Binder {
        final CountDownLatch done = new CountDownLatch(1);
        volatile int code = -1;

        @Override
        protected boolean onTransact(int what, Parcel data, Parcel reply, int flags) {
            if (what == IBinder.FIRST_CALL_TRANSACTION) {
                data.enforceInterface("android.net.IIntResultListener");
                code = data.readInt();
                done.countDown();
                return true;
            }
            return false;
        }

        Object asListener() throws Exception {
            return Class.forName("android.net.IIntResultListener$Stub").getMethod("asInterface", IBinder.class)
                    .invoke(null, this);
        }

        int await() throws InterruptedException {
            return done.await(8, TimeUnit.SECONDS) ? code : -1;
        }
    }

    static Object wifiRequestParcel() throws Exception {
        try {
            Class<?> b = Class.forName("android.net.TetheringManager$TetheringRequest$Builder");
            Object builder = b.getConstructor(int.class).newInstance(0);  // TETHERING_WIFI
            b.getMethod("setExemptFromEntitlementCheck", boolean.class).invoke(builder, true);
            b.getMethod("setShouldShowEntitlementUi", boolean.class).invoke(builder, false);
            Object req = b.getMethod("build").invoke(builder);
            Method gp = req.getClass().getDeclaredMethod("getParcel");
            gp.setAccessible(true);
            return gp.invoke(req);
        } catch (ReflectiveOperationException e) {  // fill the parcel by hand
            Class<?> c = Class.forName("android.net.TetheringRequestParcel");
            Constructor<?> k = c.getConstructor();
            Object p = k.newInstance();
            c.getField("tetheringType").setInt(p, 0);
            c.getField("exemptFromEntitlementCheck").setBoolean(p, true);
            c.getField("showProvisioningUi").setBoolean(p, false);
            try {
                c.getField("connectivityScope").setInt(p, 1);  // CONNECTIVITY_SCOPE_GLOBAL
            } catch (NoSuchFieldException ignored) {
                // older parcel
            }
            return p;
        }
    }

    static String hotspot(boolean on) throws Exception {
        Object t = service("tethering", "android.net.ITetheringConnector");
        Result r = new Result();
        if (on) {
            Object parcel = wifiRequestParcel();
            try {
                parcel.getClass().getField("uid").setInt(parcel, android.os.Process.myUid());
                parcel.getClass().getField("packageName").set(parcel, SHELL_PKG);
            } catch (NoSuchFieldException ignored) {
                // older parcel: the service fills these in
            }
            find(t, "startTethering").invoke(t, parcel, SHELL_PKG, null, r.asListener());
        } else {
            find(t, "stopTethering").invoke(t, 0, SHELL_PKG, null, r.asListener());
        }
        int code = r.await();
        if (code != 0) {
            throw new IllegalStateException(code == -1 ? "no answer from tethering" : "tethering error " + code);
        }
        for (int i = 0; i < 30; i++) {  // wait up to 6 s for the access point itself
            String s = apState();
            if (s.equals(on ? "on" : "off")) {
                return "OK hotspot " + s;
            }
            if (s.equals("failed")) {
                throw new IllegalStateException("hotspot failed to start");
            }
            Thread.sleep(200);
        }
        return "OK hotspot " + apState();
    }
}
