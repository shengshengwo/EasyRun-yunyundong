package com.easyrun.app;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;
import android.os.Process;
import android.util.Log;

/**
 * 常驻前台服务：让本地 Python 工作台在切到后台或息屏时继续存活。
 * 仅在确有跑步任务进行时持有 PARTIAL_WAKE_LOCK，空闲时释放以免耗电。
 */
public class EasyRunService extends Service {
    public static final String ACTION_STOP = "com.easyrun.app.action.STOP";

    private static final String TAG = "EasyRunService";
    private static final String CHANNEL_ID = "easyrun_backend";
    private static final int NOTIFICATION_ID = 17800;
    private static final long WAKE_LOCK_TIMEOUT_MS = 6L * 60L * 60L * 1000L;

    private PowerManager.WakeLock wakeLock;
    private volatile boolean monitoring;
    private Thread monitorThread;

    @Override
    public void onCreate() {
        super.onCreate();
        createNotificationChannel();
        PowerManager powerManager = (PowerManager) getSystemService(POWER_SERVICE);
        if (powerManager != null) {
            wakeLock = powerManager.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "EasyRun:activeRun");
            wakeLock.setReferenceCounted(false);
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && ACTION_STOP.equals(intent.getAction())) {
            exitApplication();
            return START_NOT_STICKY;
        }

        boolean foregroundReady = false;
        try {
            Notification notification = buildNotification();
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                startForeground(NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
            } else {
                startForeground(NOTIFICATION_ID, notification);
            }
            foregroundReady = true;
        } catch (Throwable error) {
            // 某些定制系统可能限制前台服务；记录原因并继续启动，至少保证前台界面可用。
            Log.e(TAG, "Unable to enter foreground mode", error);
            CrashLog.write(this, "foreground-service-start", error);
        }
        EasyRunRuntime.start(getApplicationContext());
        if (!foregroundReady) {
            stopSelf();
            return START_NOT_STICKY;
        }
        startActivityMonitor();
        // 进程若被系统回收，服务会被重建并重新启动本地后端。
        return START_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onDestroy() {
        monitoring = false;
        if (monitorThread != null) {
            monitorThread.interrupt();
            monitorThread = null;
        }
        releaseWakeLock();
        super.onDestroy();
    }

    private void createNotificationChannel() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) {
            return;
        }
        NotificationManager manager = getSystemService(NotificationManager.class);
        if (manager == null) {
            return;
        }
        NotificationChannel channel = new NotificationChannel(
                CHANNEL_ID,
                getString(R.string.notification_channel_name),
                NotificationManager.IMPORTANCE_LOW);
        channel.setDescription(getString(R.string.notification_channel_description));
        channel.setShowBadge(false);
        channel.enableVibration(false);
        channel.setSound(null, null);
        manager.createNotificationChannel(channel);
    }

    private Notification buildNotification() {
        int flags = PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE;

        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent openPendingIntent = PendingIntent.getActivity(this, 0, openIntent, flags);

        Intent stopIntent = new Intent(this, EasyRunService.class).setAction(ACTION_STOP);
        PendingIntent stopPendingIntent = PendingIntent.getService(this, 1, stopIntent, flags);

        String text = getString(R.string.notification_text);
        Notification.Builder builder = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? new Notification.Builder(this, CHANNEL_ID)
                : new Notification.Builder(this);
        builder.setSmallIcon(R.drawable.ic_stat_easyrun)
                .setColor(getColor(R.color.brand_blue))
                .setContentTitle(getString(R.string.notification_title))
                .setContentText(text)
                .setStyle(new Notification.BigTextStyle().bigText(text))
                .setContentIntent(openPendingIntent)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setShowWhen(false)
                .setAutoCancel(false)
                .setLocalOnly(true)
                .setCategory(Notification.CATEGORY_SERVICE)
                .setVisibility(Notification.VISIBILITY_PUBLIC)
                .addAction(R.drawable.ic_stat_easyrun, getString(R.string.notification_stop), stopPendingIntent);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            builder.setPriority(Notification.PRIORITY_LOW);
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            builder.setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE);
        }
        return builder.build();
    }

    private void startActivityMonitor() {
        if (monitoring) {
            return;
        }
        monitoring = true;
        monitorThread = new Thread(() -> {
            while (monitoring) {
                try {
                    boolean busy = EasyRunRuntime.isBackendBusy();
                    if (busy) {
                        if (wakeLock != null && !wakeLock.isHeld()) {
                            wakeLock.acquire(WAKE_LOCK_TIMEOUT_MS);
                            Log.i(TAG, "Active task detected; holding CPU wake lock");
                        }
                    } else {
                        releaseWakeLock();
                    }
                    Thread.sleep(1000L);
                } catch (InterruptedException interrupted) {
                    Thread.currentThread().interrupt();
                    break;
                } catch (Throwable error) {
                    // 状态监控绝不能拖垮前台服务；稍后继续尝试。
                    Log.w(TAG, "Activity monitor error", error);
                    try {
                        Thread.sleep(1000L);
                    } catch (InterruptedException interrupted) {
                        Thread.currentThread().interrupt();
                        break;
                    }
                }
            }
            releaseWakeLock();
        }, "easyrun-activity-monitor");
        monitorThread.setDaemon(true);
        monitorThread.start();
    }

    private void releaseWakeLock() {
        try {
            if (wakeLock != null && wakeLock.isHeld()) {
                wakeLock.release();
                Log.i(TAG, "Task finished; CPU wake lock released");
            }
        } catch (RuntimeException error) {
            Log.w(TAG, "Unable to release wake lock", error);
        }
    }

    private void exitApplication() {
        monitoring = false;
        if (monitorThread != null) {
            monitorThread.interrupt();
            monitorThread = null;
        }
        releaseWakeLock();
        stopForeground(STOP_FOREGROUND_REMOVE);
        stopSelf();
        Process.killProcess(Process.myPid());
    }
}
