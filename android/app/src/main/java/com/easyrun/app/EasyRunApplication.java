package com.easyrun.app;

import android.util.Log;

import com.chaquo.python.android.PyApplication;

/**
 * 自定义 Application 启动器：保留 Chaquopy 的 Python 初始化，但把启动异常记录下来
 * 并交给 Activity 显示，而不是让应用在启动闪屏后无提示退出。
 */
public class EasyRunApplication extends PyApplication {
    private static final String TAG = "EasyRunApp";
    private static volatile String pythonStartupError = "";

    public static String getPythonStartupError() {
        return pythonStartupError;
    }

    @Override
    public void onCreate() {
        final Thread.UncaughtExceptionHandler previous = Thread.getDefaultUncaughtExceptionHandler();
        Thread.setDefaultUncaughtExceptionHandler((thread, error) -> {
            Log.e(TAG, "Uncaught exception on thread " + thread.getName(), error);
            try {
                CrashLog.write(this, "uncaught:" + thread.getName(), error);
            } catch (Throwable ignored) {
            }
            if (previous != null) {
                previous.uncaughtException(thread, error);
            } else {
                android.os.Process.killProcess(android.os.Process.myPid());
                System.exit(10);
            }
        });
        try {
            super.onCreate();
            pythonStartupError = "";
            Log.i(TAG, "Chaquopy Python initialized");
        } catch (Throwable error) {
            pythonStartupError = CrashLog.concise(error);
            Log.e(TAG, "Chaquopy Python initialization failed", error);
            try {
                CrashLog.write(this, "python-application-startup", error);
            } catch (Throwable ignored) {
            }
            // 不让启动异常直接杀死进程；由 MainActivity 的原生错误页展示并支持分享日志。
        }
    }
}
