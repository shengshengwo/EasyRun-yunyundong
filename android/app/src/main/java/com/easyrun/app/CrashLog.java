package com.easyrun.app;

import android.content.Context;
import android.content.pm.PackageInfo;
import android.os.Build;
import android.util.Log;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.PrintWriter;
import java.io.StringWriter;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

/** 把启动异常写入应用私有日志；不记录账号、密码或网页内容。 */
public final class CrashLog {
    private static final String TAG = "EasyRunCrash";
    private static final String FILE_NAME = "easyrun-crash.log";
    private static final int MAX_BYTES = 64 * 1024;

    private CrashLog() {}

    public static synchronized File write(Context context, String label, Throwable error) {
        return writeText(context, label, stackTrace(error));
    }

    public static synchronized File writeText(Context context, String label, String detail) {
        String stamp = new SimpleDateFormat("yyyy-MM-dd HH:mm:ss Z", Locale.US).format(new Date());
        String entry = "\n===== " + stamp + " | " + label + " =====\n"
                + deviceInfo(context) + "\n" + detail + "\n";
        File internal = new File(context.getFilesDir(), FILE_NAME);
        writeFile(internal, entry);
        File external = null;
        try {
            File dir = context.getExternalFilesDir("logs");
            if (dir != null) {
                external = new File(dir, FILE_NAME);
                writeFile(external, entry);
            }
        } catch (Throwable ignored) {
            // 外部应用目录不可用时仍保留内部日志。
        }
        return external != null ? external : internal;
    }

    public static synchronized String read(Context context) {
        File external = null;
        try {
            File dir = context.getExternalFilesDir("logs");
            if (dir != null) {
                external = new File(dir, FILE_NAME);
            }
        } catch (Throwable ignored) {
        }
        String text = readFile(external);
        if (text.isEmpty()) {
            text = readFile(new File(context.getFilesDir(), FILE_NAME));
        }
        return text;
    }

    public static String stackTrace(Throwable error) {
        if (error == null) {
            return "(no exception)";
        }
        StringWriter buffer = new StringWriter();
        error.printStackTrace(new PrintWriter(buffer));
        return buffer.toString();
    }

    /** 适合直接显示在错误页的一段简短说明。 */
    public static String concise(Throwable error) {
        if (error == null) {
            return "未知错误";
        }
        Throwable root = error;
        while (root.getCause() != null && root.getCause() != root) {
            root = root.getCause();
        }
        String text = root.getMessage();
        String name = root.getClass().getSimpleName();
        if (text == null || text.trim().isEmpty()) {
            return name;
        }
        text = text.trim();
        if (text.length() > 650) {
            text = text.substring(text.length() - 650);
        }
        return name + ": " + text;
    }

    public static String deviceInfo(Context context) {
        String version = "?";
        try {
            PackageInfo info = context.getPackageManager().getPackageInfo(context.getPackageName(), 0);
            version = info.versionName + " (" + info.versionCode + ")";
        } catch (Throwable ignored) {
        }
        return "app=" + version + " package=" + context.getPackageName()
                + " device=" + Build.MANUFACTURER + " " + Build.MODEL
                + " android=" + Build.VERSION.RELEASE + " sdk=" + Build.VERSION.SDK_INT
                + " abis=" + String.join(",", Build.SUPPORTED_ABIS);
    }

    private static void writeFile(File target, String entry) {
        try {
            File parent = target.getParentFile();
            if (parent != null && !parent.exists()) {
                parent.mkdirs();
            }
            byte[] existing = readBytes(target);
            byte[] added = entry.getBytes(StandardCharsets.UTF_8);
            int keepExisting = Math.max(0, Math.min(existing.length, MAX_BYTES - added.length));
            int newLength = keepExisting + added.length;
            if (newLength > MAX_BYTES) {
                added = new String(added, StandardCharsets.UTF_8)
                        .substring(Math.max(0, added.length - MAX_BYTES + keepExisting))
                        .getBytes(StandardCharsets.UTF_8);
                newLength = keepExisting + added.length;
            }
            byte[] combined = new byte[newLength];
            if (keepExisting > 0) {
                System.arraycopy(existing, existing.length - keepExisting, combined, 0, keepExisting);
            }
            System.arraycopy(added, 0, combined, keepExisting, added.length);
            try (FileOutputStream stream = new FileOutputStream(target, false)) {
                stream.write(combined);
                stream.flush();
            }
        } catch (Throwable failure) {
            Log.w(TAG, "Unable to persist crash log", failure);
        }
    }

    private static String readFile(File file) {
        if (file == null) {
            return "";
        }
        try {
            return new String(readBytes(file), StandardCharsets.UTF_8);
        } catch (Throwable ignored) {
            return "";
        }
    }

    private static byte[] readBytes(File file) {
        if (file == null || !file.isFile()) {
            return new byte[0];
        }
        try (FileInputStream input = new FileInputStream(file);
             ByteArrayOutputStream output = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[4096];
            int count;
            while ((count = input.read(buffer)) != -1) {
                output.write(buffer, 0, count);
            }
            return output.toByteArray();
        } catch (Throwable ignored) {
            return new byte[0];
        }
    }
}
