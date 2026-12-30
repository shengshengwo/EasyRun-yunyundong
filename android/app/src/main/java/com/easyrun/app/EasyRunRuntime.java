package com.easyrun.app;

import android.content.Context;
import android.util.Log;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;

import java.util.concurrent.CopyOnWriteArrayList;

/**
 * 管理进程内唯一的 Python 后端。Activity 只负责界面，前台服务负责进程存活；
 * 真正的 EasyRun 逻辑全部由 Android 包内的 easyrun_android 桥接模块启动。
 */
public final class EasyRunRuntime {
    public enum State { STOPPED, STARTING, RUNNING, ERROR }

    public interface Listener {
        void onStateChanged(State state, String baseUrl, String errorMessage);
    }

    private static final String TAG = "EasyRunRuntime";
    private static final Object LOCK = new Object();
    private static final CopyOnWriteArrayList<Listener> LISTENERS = new CopyOnWriteArrayList<>();

    private static State state = State.STOPPED;
    private static String baseUrl = "";
    private static String errorMessage = "";
    private static PyObject bridgeModule;

    private EasyRunRuntime() {}

    public static void addListener(Listener listener) {
        synchronized (LOCK) {
            if (!LISTENERS.contains(listener)) {
                LISTENERS.add(listener);
            }
            dispatchLocked();
        }
    }

    public static void removeListener(Listener listener) {
        LISTENERS.remove(listener);
    }

    /** 启动或重试后端。已在启动中或已运行时重复调用是安全的。 */
    public static void start(Context context) {
        final Context appContext = context.getApplicationContext();
        final Thread worker;
        synchronized (LOCK) {
            if (state == State.STARTING || state == State.RUNNING) {
                return;
            }
            String nativeStartupError = EasyRunApplication.getPythonStartupError();
            if (!nativeStartupError.isEmpty()) {
                bridgeModule = null;
                state = State.ERROR;
                baseUrl = "";
                errorMessage = nativeStartupError;
                dispatchLocked();
                return;
            }
            state = State.STARTING;
            baseUrl = "";
            errorMessage = "";
            worker = new Thread(() -> launchBackend(appContext), "easyrun-backend");
            dispatchLocked();
        }
        // 先在锁内把 STARTING 通知出去，再真正启动线程，避免快速启动时 UI 收到乱序状态。
        worker.start();
    }

    private static void launchBackend(Context appContext) {
        try {
            PyObject module = Python.getInstance().getModule("easyrun_android");
            PyObject result = module.callAttr("start", appContext.getFilesDir().getAbsolutePath());
            int port = Integer.parseInt(result.toString());
            if (port < 1 || port > 65535) {
                throw new IllegalStateException("Invalid backend port: " + port);
            }
            synchronized (LOCK) {
                bridgeModule = module;
                state = State.RUNNING;
                baseUrl = "http://127.0.0.1:" + port + "/";
                errorMessage = "";
                dispatchLocked();
            }
            Log.i(TAG, "EasyRun backend is ready on port " + port);
        } catch (Throwable error) {
            Log.e(TAG, "EasyRun backend failed to start", error);
            CrashLog.write(appContext, "python-backend-startup", error);
            synchronized (LOCK) {
                bridgeModule = null;
                state = State.ERROR;
                baseUrl = "";
                errorMessage = CrashLog.concise(error);
                dispatchLocked();
            }
        }
    }

    /** 后台是否有活跃的跑步 / 复现 / 批量任务，用于决定是否持有 CPU 唤醒锁。 */
    public static boolean isBackendBusy() {
        if (state != State.RUNNING) {
            return false;
        }
        PyObject module = bridgeModule;
        if (module == null) {
            return false;
        }
        try {
            Boolean busy = module.callAttr("is_busy").toJava(Boolean.class);
            return busy != null && busy;
        } catch (Throwable error) {
            Log.w(TAG, "Unable to query EasyRun task state", error);
            return false;
        }
    }

    public static State getState() {
        synchronized (LOCK) {
            return state;
        }
    }

    public static String getBaseUrl() {
        synchronized (LOCK) {
            return baseUrl;
        }
    }

    private static void dispatchLocked() {
        for (Listener listener : LISTENERS) {
            try {
                listener.onStateChanged(state, baseUrl, errorMessage);
            } catch (RuntimeException error) {
                Log.w(TAG, "Runtime listener failed", error);
            }
        }
    }

}
