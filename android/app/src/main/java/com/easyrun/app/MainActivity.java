package com.easyrun.app;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ActivityNotFoundException;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.Insets;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.util.Log;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.webkit.JsResult;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import java.util.Locale;
import java.util.ArrayList;

/**
 * 原生外壳：没有改写 EasyRun 的前端，把原有本地工作台加载进移动端 WebView。
 * 原生层只处理启动/错误页、系统栏与输入法、JavaScript 确认框、返回键和通知权限。
 */
public class MainActivity extends Activity {
    private static final String TAG = "EasyRunActivity";
    private static final String WEB_TAG = "EasyRunWeb";
    private static final int REQUEST_NOTIFICATIONS = 17800;
    private static final int REQUEST_FILE_CHOOSER = 17801;

    private View root;
    private WebView webView;
    private View loadingOverlay;
    private View errorOverlay;
    private TextView errorTitle;
    private TextView errorDetail;
    private Button retryButton;
    private Button shareButton;

    private EasyRunRuntime.Listener runtimeListener;
    private String loadedUrl;
    private String currentDiagnosticText = "";
    private boolean debuggable;
    private boolean pageFailed;
    private boolean backendFailure;
    private AlertDialog jsDialog;
    private ValueCallback<Uri[]> pendingFileChooser;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        try {
            super.onCreate(savedInstanceState);
            initialize(savedInstanceState);
        } catch (Throwable error) {
            Log.e(TAG, "Activity initialization failed", error);
            try {
                CrashLog.write(this, "activity-initialization", error);
            } catch (Throwable ignored) {
            }
            showFatalFallback(error);
        }
    }

    private void initialize(Bundle savedInstanceState) {
        debuggable = (getApplicationInfo().flags & ApplicationInfo.FLAG_DEBUGGABLE) != 0;
        setContentView(R.layout.activity_main);
        // 必须先安装内容视图让 DecorView 就绪，再访问 WindowInsetsController；
        // 在 setContentView 之前调用 window.getInsetsController() 会在 Android 11+ 空指针闪退。
        configureWindow();

        root = findViewById(R.id.root);
        webView = findViewById(R.id.webView);
        loadingOverlay = findViewById(R.id.loadingOverlay);
        errorOverlay = findViewById(R.id.errorOverlay);
        errorTitle = findViewById(R.id.errorTitle);
        errorDetail = findViewById(R.id.errorDetail);
        retryButton = findViewById(R.id.retryButton);
        shareButton = findViewById(R.id.shareButton);

        applySystemBarInsets();
        configureWebView();
        retryButton.setOnClickListener(view -> retry());
        shareButton.setOnClickListener(view -> shareDiagnostics());

        runtimeListener = (state, baseUrl, errorMessage) ->
                runOnUiThread(() -> renderRuntimeState(state, baseUrl, errorMessage));
        EasyRunRuntime.addListener(runtimeListener);
        startBackendService();

        if (savedInstanceState == null) {
            requestNotificationPermission();
        }
    }

    private void configureWindow() {
        Window window = getWindow();
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            window.setDecorFitsSystemWindows(false);
            window.setStatusBarColor(Color.TRANSPARENT);
            window.setNavigationBarColor(Color.TRANSPARENT);
            window.setStatusBarContrastEnforced(false);
            window.setNavigationBarContrastEnforced(false);
            WindowInsetsController controller = window.getInsetsController();
            if (controller != null) {
                int lightBars = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                        | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
                controller.setSystemBarsAppearance(lightBars, lightBars);
            }
        } else {
            int background = getColor(R.color.app_background);
            window.setStatusBarColor(background);
            window.setNavigationBarColor(background);
            int flags = View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                flags |= View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
            }
            window.getDecorView().setSystemUiVisibility(flags);
        }
    }

    private void applySystemBarInsets() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) {
            return;
        }
        // targetSdk 36 在 Android 15+ 强制全面屏；给根布局留出状态栏、刘海、导航栏和输入法空间。
        root.setOnApplyWindowInsetsListener((view, windowInsets) -> {
            Insets bars = windowInsets.getInsets(
                    WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            Insets ime = windowInsets.getInsets(WindowInsets.Type.ime());
            view.setPadding(bars.left, bars.top, bars.right, Math.max(bars.bottom, ime.bottom));
            return windowInsets;
        });
        root.requestApplyInsets();
    }

    private void configureWebView() {
        if (debuggable) {
            WebView.setWebContentsDebuggingEnabled(true);
        }
        webView.setBackgroundColor(getColor(R.color.app_background));
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setAllowFileAccessFromFileURLs(false);
        settings.setAllowUniversalAccessFromFileURLs(false);
        settings.setJavaScriptCanOpenWindowsAutomatically(false);
        settings.setSupportMultipleWindows(false);
        settings.setSupportZoom(false);
        settings.setBuiltInZoomControls(false);
        settings.setDisplayZoomControls(false);
        settings.setLoadsImagesAutomatically(true);
        settings.setUseWideViewPort(true);
        settings.setLoadWithOverviewMode(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            settings.setSafeBrowsingEnabled(true);
        }

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if (isLocalWorkbench(uri)) {
                    return false;
                }
                openExternalLink(uri);
                return true;
            }

            @Override
            public void onPageStarted(WebView view, String url, Bitmap favicon) {
                super.onPageStarted(view, url, favicon);
                if (url != null && url.equals(loadedUrl)) {
                    pageFailed = false;
                }
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                if (pageFailed) {
                    return;
                }
                loadingOverlay.setVisibility(View.GONE);
                errorOverlay.setVisibility(View.GONE);
                webView.setVisibility(View.VISIBLE);
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                super.onReceivedError(view, request, error);
                if (!request.isForMainFrame()) {
                    return;
                }
                pageFailed = true;
                String detail = String.format(Locale.ROOT, "%s（%d）",
                        String.valueOf(error.getDescription()), error.getErrorCode());
                showError(getString(R.string.page_error_title), detail, false);
            }

            @Override
            public void onReceivedHttpError(WebView view, WebResourceRequest request,
                                            WebResourceResponse errorResponse) {
                super.onReceivedHttpError(view, request, errorResponse);
                if (!request.isForMainFrame() || errorResponse.getStatusCode() < 400) {
                    return;
                }
                pageFailed = true;
                String detail = String.format(Locale.ROOT, "HTTP %d · %s",
                        errorResponse.getStatusCode(), String.valueOf(request.getUrl()));
                showError(getString(R.string.page_error_title), detail, false);
            }

            @Override
            public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
                Log.e(TAG, "WebView renderer gone, crashed=" + detail.didCrash());
                if (root instanceof ViewGroup) {
                    ((ViewGroup) root).removeView(view);
                }
                if (webView == view) {
                    webView.destroy();
                    webView = null;
                }
                // 渲染进程可能被系统回收；重建界面但保留前台服务与正在执行的任务。
                runOnUiThread(MainActivity.this::recreate);
                return true;
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onJsAlert(WebView view, String url, String message, JsResult result) {
                showJsDialog(new AlertDialog.Builder(MainActivity.this)
                        .setTitle(R.string.app_name)
                        .setMessage(message)
                        .setPositiveButton(R.string.confirm_ok, (dialog, which) -> result.confirm())
                        .setOnCancelListener(dialog -> result.cancel()), result);
                return true;
            }

            @Override
            public boolean onJsConfirm(WebView view, String url, String message, JsResult result) {
                showJsDialog(new AlertDialog.Builder(MainActivity.this)
                        .setTitle(R.string.app_name)
                        .setMessage(message)
                        .setPositiveButton(R.string.confirm_ok, (dialog, which) -> result.confirm())
                        .setNegativeButton(R.string.confirm_cancel, (dialog, which) -> result.cancel())
                        .setOnCancelListener(dialog -> result.cancel()), result);
                return true;
            }

            @Override
            public boolean onConsoleMessage(android.webkit.ConsoleMessage message) {
                if (debuggable) {
                    Log.d(WEB_TAG, message.message() + " @ " + message.lineNumber()
                            + ":" + message.sourceId());
                }
                return true;
            }

            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback,
                                             WebChromeClient.FileChooserParams params) {
                if (pendingFileChooser != null) {
                    pendingFileChooser.onReceiveValue(null);
                }
                pendingFileChooser = callback;
                Intent intent = new Intent(Intent.ACTION_GET_CONTENT);
                intent.addCategory(Intent.CATEGORY_OPENABLE);
                intent.setType("image/*");
                intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                try {
                    startActivityForResult(Intent.createChooser(
                            intent, getString(R.string.face_photo_chooser_title)),
                            REQUEST_FILE_CHOOSER);
                } catch (ActivityNotFoundException error) {
                    pendingFileChooser = null;
                    callback.onReceiveValue(null);
                    Toast.makeText(MainActivity.this,
                            R.string.file_chooser_unavailable, Toast.LENGTH_SHORT).show();
                }
                return true;
            }
        });
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != REQUEST_FILE_CHOOSER) {
            return;
        }
        ValueCallback<Uri[]> callback = pendingFileChooser;
        pendingFileChooser = null;
        if (callback == null) {
            return;
        }
        if (resultCode != RESULT_OK || data == null) {
            callback.onReceiveValue(null);
            return;
        }
        ArrayList<Uri> selected = new ArrayList<>();
        ClipData clip = data.getClipData();
        if (clip != null) {
            for (int index = 0; index < clip.getItemCount(); index += 1) {
                Uri uri = clip.getItemAt(index).getUri();
                if (uri != null) selected.add(uri);
            }
        } else if (data.getData() != null) {
            selected.add(data.getData());
        }
        callback.onReceiveValue(selected.isEmpty()
                ? null : selected.toArray(new Uri[0]));
    }

    private void showJsDialog(AlertDialog.Builder builder, JsResult result) {
        if (isFinishing() || isDestroyed()) {
            result.cancel();
            return;
        }
        if (jsDialog != null && jsDialog.isShowing()) {
            jsDialog.dismiss();
        }
        jsDialog = builder.create();
        jsDialog.setOnDismissListener(dialog -> {
            if (jsDialog == dialog) {
                jsDialog = null;
            }
        });
        jsDialog.show();
    }

    private boolean isLocalWorkbench(Uri uri) {
        if (uri == null || !"http".equalsIgnoreCase(uri.getScheme())) {
            return false;
        }
        String host = uri.getHost();
        return "127.0.0.1".equals(host) || "localhost".equals(host);
    }

    private void openExternalLink(Uri uri) {
        if (uri == null) {
            return;
        }
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, uri));
        } catch (ActivityNotFoundException error) {
            Toast.makeText(this, R.string.external_link_unavailable, Toast.LENGTH_SHORT).show();
        }
    }

    private void renderRuntimeState(EasyRunRuntime.State state, String baseUrl, String errorMessage) {
        if (isFinishing() || isDestroyed()) {
            return;
        }
        if (state == EasyRunRuntime.State.RUNNING) {
            if (baseUrl == null || baseUrl.isEmpty()) {
                showError(getString(R.string.error_title), getString(R.string.error_default), true);
                return;
            }
            if (!baseUrl.equals(loadedUrl)) {
                loadedUrl = baseUrl;
                pageFailed = false;
                showLoading();
                webView.loadUrl(baseUrl);
            }
        } else if (state == EasyRunRuntime.State.ERROR) {
            String detail = errorMessage == null || errorMessage.trim().isEmpty()
                    ? getString(R.string.error_default) : errorMessage;
            showError(getString(R.string.error_title), detail, true);
        } else if (loadedUrl == null) {
            showLoading();
        }
    }

    private void showLoading() {
        backendFailure = false;
        errorOverlay.setVisibility(View.GONE);
        loadingOverlay.setVisibility(View.VISIBLE);
        if (webView != null) {
            webView.setVisibility(View.INVISIBLE);
        }
    }

    private void showError(String title, String detail, boolean backend) {
        backendFailure = backend;
        currentDiagnosticText = detail;
        loadingOverlay.setVisibility(View.GONE);
        errorTitle.setText(title);
        errorDetail.setText(detail);
        retryButton.setVisibility(View.VISIBLE);
        if (shareButton != null) {
            shareButton.setVisibility(View.VISIBLE);
        }
        errorOverlay.setVisibility(View.VISIBLE);
        if (webView != null) {
            webView.setVisibility(View.INVISIBLE);
        }
    }

    /** 启动失败时尽量展示具体原因，并允许把日志分享给开发者。 */
    private void shareDiagnostics() {
        String saved = CrashLog.read(this);
        StringBuilder body = new StringBuilder();
        body.append("EasyRun Android 启动错误\n\n");
        if (currentDiagnosticText != null && !currentDiagnosticText.isEmpty()) {
            body.append(currentDiagnosticText).append("\n\n");
        }
        body.append(CrashLog.deviceInfo(this)).append("\n\n");
        body.append(saved.isEmpty() ? "(没有额外日志)" : saved).append("\n\n");
        body.append(getString(R.string.share_log_footer));
        String text = body.toString();
        Intent send = new Intent(Intent.ACTION_SEND)
                .setType("text/plain")
                .putExtra(Intent.EXTRA_SUBJECT, getString(R.string.share_log_subject))
                .putExtra(Intent.EXTRA_TEXT, text);
        try {
            startActivity(Intent.createChooser(send, getString(R.string.share_log_title)));
        } catch (Throwable error) {
            try {
                ClipboardManager clipboard =
                        (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
                if (clipboard != null) {
                    clipboard.setPrimaryClip(ClipData.newPlainText("EasyRun error log", text));
                }
                Toast.makeText(this, "错误日志已复制到剪贴板", Toast.LENGTH_LONG).show();
            } catch (Throwable ignored) {
                Log.e(TAG, "Unable to share diagnostics", error);
            }
        }
    }

    /** 极端情况下（甚至主题或布局初始化失败）仍提供一个原生可读的错误页。 */
    private void showFatalFallback(Throwable error) {
        try {
            String detail = CrashLog.concise(error);
            currentDiagnosticText = detail;
            setTheme(android.R.style.Theme_Material_Light_NoActionBar);
            LinearLayout layout = new LinearLayout(this);
            layout.setOrientation(LinearLayout.VERTICAL);
            layout.setGravity(android.view.Gravity.CENTER);
            int padding = Math.round(28 * getResources().getDisplayMetrics().density);
            layout.setPadding(padding, padding, padding, padding);
            layout.setBackgroundColor(Color.rgb(245, 245, 247));

            TextView title = new TextView(this);
            title.setText(R.string.error_title);
            title.setTextColor(Color.rgb(23, 32, 51));
            title.setTextSize(20);
            title.setGravity(android.view.Gravity.CENTER);
            layout.addView(title);

            TextView description = new TextView(this);
            description.setText(detail + "\n\n请点击下方按钮分享错误日志。");
            description.setTextColor(Color.rgb(100, 116, 139));
            description.setTextSize(13);
            description.setGravity(android.view.Gravity.CENTER);
            description.setTextIsSelectable(true);
            LinearLayout.LayoutParams descParams = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            descParams.topMargin = Math.round(12 * getResources().getDisplayMetrics().density);
            layout.addView(description, descParams);

            Button share = new Button(this);
            share.setText(R.string.action_share_log);
            share.setAllCaps(false);
            share.setOnClickListener(view -> shareDiagnostics());
            LinearLayout.LayoutParams shareParams = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            shareParams.topMargin = Math.round(24 * getResources().getDisplayMetrics().density);
            layout.addView(share, shareParams);
            setContentView(layout);
        } catch (Throwable fallbackError) {
            Log.e(TAG, "Unable to display fallback error page", fallbackError);
        }
    }

    private void retry() {
        if (backendFailure) {
            showLoading();
            EasyRunRuntime.start(getApplicationContext());
            startBackendService();
            return;
        }
        pageFailed = false;
        showLoading();
        if (loadedUrl != null && webView != null) {
            webView.loadUrl(loadedUrl);
        } else {
            EasyRunRuntime.start(getApplicationContext());
            startBackendService();
        }
    }

    private void startBackendService() {
        Intent service = new Intent(this, EasyRunService.class);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            startForegroundService(service);
        } else {
            startService(service);
        }
    }

    private void requestNotificationPermission() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU
                && checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{android.Manifest.permission.POST_NOTIFICATIONS},
                    REQUEST_NOTIFICATIONS);
        }
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.getVisibility() == View.VISIBLE && webView.canGoBack()) {
            webView.goBack();
            return;
        }
        if (EasyRunRuntime.isBackendBusy()) {
            // 任务执行中返回只退到后台；通知栏的“退出”才会真正结束进程。
            moveTaskToBack(true);
            Toast.makeText(this, R.string.running_in_background, Toast.LENGTH_SHORT).show();
            return;
        }
        Intent stop = new Intent(this, EasyRunService.class).setAction(EasyRunService.ACTION_STOP);
        startService(stop);
        super.onBackPressed();
    }

    @Override
    protected void onDestroy() {
        if (runtimeListener != null) {
            EasyRunRuntime.removeListener(runtimeListener);
            runtimeListener = null;
        }
        if (jsDialog != null) {
            if (jsDialog.isShowing()) {
                jsDialog.dismiss();
            }
            jsDialog = null;
        }
        if (pendingFileChooser != null) {
            pendingFileChooser.onReceiveValue(null);
            pendingFileChooser = null;
        }
        if (webView != null) {
            webView.stopLoading();
            webView.setWebChromeClient(null);
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
