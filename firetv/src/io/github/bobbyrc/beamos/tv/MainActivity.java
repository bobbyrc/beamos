package io.github.bobbyrc.beamos.tv;

import android.app.Activity;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.StateListDrawable;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.Settings;
import android.view.Gravity;
import android.view.KeyEvent;
import android.view.View;
import android.view.WindowManager;
import android.webkit.ConsoleMessage;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.util.Map;

/** The screens, and the web view that shows the relay's player page. The rules for orders are in Orders, those for pairing in Pairing. */
public class MainActivity extends Activity implements Orders.Screen, Orders.Store {
    private static final int PORT = 18790;
    private static final int BACKGROUND = 0xff0b0e15;
    private static final int TEXT = 0xffeceef1;
    private static final int TEXT_2 = 0xffa3abb6;
    private static final int ACCENT = 0xff53bdc6;
    private static final int ON_ACCENT = 0xff04191c;
    private static final int SURFACE = 0xff1f2633;
    private static final long UNUSED_MS = 30_000;
    private static final long CONNECTED_MS = 4_000;
    private static final long CONTACT_MS = 15_000;
    private static final long LEAVE_MS = 1_000; // an order to play something else may follow a stop at once

    private final Handler ui = new Handler(Looper.getMainLooper());
    private final Runnable leave = this::finish;
    private final Runnable tickCode = this::showCode;
    private SharedPreferences saved;
    private WebView web;
    private FrameLayout root;
    private Pairing pairing;
    private Orders orders;
    private Server server;
    private TextView codeText;
    private Runnable back; // what the Back key does on this screen, or null to leave
    private Contact contact;
    private long video; // the number of the play whose page is shown, or 0

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        saved = getSharedPreferences("beamos", MODE_PRIVATE);
        if (!saved.contains("tv")) saved.edit().putString("tv", Wire.hex(Wire.random(16))).apply();
        byte[] tv;
        try {
            tv = Wire.unhex(saved.getString("tv", null), 16);
        } catch (Wire.Invalid e) {
            throw new IllegalStateException(e);
        }
        String name = Wire.cleanName(Settings.Global.getString(getContentResolver(), "device_name"), "Fire TV");
        root = new FrameLayout(this);
        root.setBackgroundColor(BACKGROUND);
        web = webView();
        setContentView(root);
        pairing = new Pairing(tv, name, SystemClock::elapsedRealtime);
        orders = new Orders(pairing, this, this, version(), SystemClock::elapsedRealtime);
        opened(getIntent());
        serve(tv, name);
    }

    private String version() {
        try {
            return getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
        } catch (PackageManager.NameNotFoundException e) {
            throw new IllegalStateException(e);
        }
    }

    private void serve(byte[] tv, String name) {
        if (isFinishing() || isDestroyed()) return;
        try {
            server = new Server(new InetSocketAddress(PORT), tv, name, pairing, orders);
        } catch (IOException e) {
            ui.postDelayed(() -> serve(tv, name), 1000); // an app that is just closing still has the port
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if (video == 0) opened(intent);
    }

    /** DIAL data is ignored: what to play comes only as a proved order. */
    private void opened(Intent intent) {
        ui.removeCallbacks(leave);
        if (orders.names().isEmpty()) {
            pair();
        } else {
            ready();
            boolean dial = intent.hasExtra("com.amazon.extra.DIAL_PARAM") || intent.hasExtra("com.amazon.extra.DIAL_ADDITIONAL_DATA_URL");
            if (dial) ui.postDelayed(leave, UNUSED_MS);
        }
    }

    // ---- orders, from the server's threads ----

    @Override
    public void play(String url, long number) {
        ui.post(() -> {
            if (isFinishing()) return;
            ui.removeCallbacks(leave);
            show(web);
            keepOn(true);
            video = number;
            web.requestFocus();
            web.loadUrl(url);
            if (contact != null) contact.interrupt();
            contact = new Contact(url, CONTACT_MS, SystemClock::elapsedRealtime, () -> ui.post(() -> {
                if (video == number) closeVideo();
            }));
            contact.start();
        });
    }

    @Override
    public void stop() {
        ui.post(this::closeVideo);
    }

    @Override
    public void paired(String name) {
        ui.post(() -> {
            if (video != 0) return;
            ui.removeCallbacks(leave);
            screen("Connected to " + name, "You can now cast from Beamos to this TV.");
            keepOn(false);
            ui.postDelayed(() -> {
                if (video == 0) ready();
            }, CONNECTED_MS);
        });
    }

    @Override
    public String load() {
        return saved.getString("pairings", null);
    }

    @Override
    public void save(String pairings) {
        saved.edit().putString("pairings", pairings).apply();
    }

    // ---- the video ----

    /** The app closes after a video, so that the TV shows again what was there before. */
    private void closeVideo() {
        if (video == 0) return;
        orders.ended(video);
        video = 0;
        web.loadUrl("about:blank"); // the page reports to the relay that it left
        ui.postDelayed(leave, LEAVE_MS);
    }

    private WebView webView() {
        WebView w = new WebView(this);
        w.setBackgroundColor(Color.BLACK);
        w.getSettings().setJavaScriptEnabled(true);
        w.getSettings().setAllowFileAccess(false);
        w.getSettings().setAllowContentAccess(false);
        w.getSettings().setMediaPlaybackRequiresUserGesture(false);
        w.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                return true; // the page never navigates, and nothing else may
            }

            @Override
            public void onPageFinished(WebView v, String url) {
                // The page starts muted, for browsers that need a key press before sound.
                if (video != 0) v.evaluateJavascript("document.querySelector('video').muted = false", null);
            }

            @Override
            public void onReceivedHttpError(WebView v, WebResourceRequest r, WebResourceResponse answer) {
                if (r.isForMainFrame()) closeVideo();
            }

            @Override
            public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
                if (r.isForMainFrame()) closeVideo();
            }

            @Override
            public boolean onRenderProcessGone(WebView v, RenderProcessGoneDetail d) {
                orders.ended(video);
                video = 0;
                finish();
                return true;
            }
        });
        w.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onConsoleMessage(ConsoleMessage m) {
                return true; // the default log line would hold the page's address
            }
        });
        return w;
    }

    // ---- the screens ----

    private void ready() {
        pairing.close();
        keepOn(false);
        Map<String, String> names = orders.names();
        if (names.isEmpty()) {
            pair();
            return;
        }
        LinearLayout s = screen("Ready", "Choose something in Beamos and cast it to this TV.");
        button(s, "Connect another Beamos", this::pair).requestFocus();
        button(s, "Connected: " + names.size(), this::connected);
    }

    private void pair() {
        pairing.open();
        keepOn(true);
        LinearLayout s = screen("Connect to Beamos", "In Beamos, open Settings, choose Add TV and pick this Fire TV.\nThen enter this code:");
        if (!orders.names().isEmpty()) back = this::ready;
        codeText = text(s, "", 64, ACCENT);
        codeText.setTypeface(Typeface.MONOSPACE, Typeface.BOLD);
        showCode();
    }

    private void showCode() {
        ui.removeCallbacks(tickCode);
        String code = pairing.code();
        if (code == null) return; // connected, or another screen
        codeText.setText(code.substring(0, 4) + "-" + code.substring(4));
        codeText.setContentDescription(code.replace("", " ").trim()); // read out letter by letter
        ui.postDelayed(tickCode, 1000);
    }

    private void connected() {
        LinearLayout s = screen("Connected", "These can cast to this TV.");
        back = this::ready;
        for (Map.Entry<String, String> e : orders.names().entrySet()) button(s, "Remove " + e.getValue(), () -> remove(e.getKey(), e.getValue()));
        button(s, "Back", this::ready).requestFocus();
    }

    private void remove(String id, String name) {
        LinearLayout s = screen("Remove " + name + "?", "It can't cast to this TV until you connect it again.");
        back = this::connected;
        button(s, "Keep", this::connected).requestFocus();
        button(s, "Remove", () -> {
            orders.remove(id);
            if (orders.names().isEmpty()) pair();
            else connected();
        });
    }

    private LinearLayout screen(String title, String line) {
        back = null;
        LinearLayout s = new LinearLayout(this);
        s.setOrientation(LinearLayout.VERTICAL);
        s.setGravity(Gravity.CENTER);
        s.setPadding(dp(96), dp(48), dp(96), dp(48)); // a TV may cut off its edges
        text(s, title, 36, TEXT).setTypeface(Typeface.DEFAULT_BOLD);
        text(s, line, 22, TEXT_2);
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.addView(s);
        show(scroll);
        return s;
    }

    private void show(View view) {
        root.removeAllViews();
        root.addView(view);
    }

    private TextView text(LinearLayout parent, String text, int size, int color) {
        TextView t = new TextView(this);
        t.setText(text);
        t.setTextSize(size);
        t.setTextColor(color);
        t.setGravity(Gravity.CENTER);
        add(parent, t, 16);
        return t;
    }

    private Button button(LinearLayout parent, String text, Runnable action) {
        Button b = new Button(this);
        b.setText(text);
        b.setAllCaps(false);
        b.setTextSize(20);
        b.setMinWidth(dp(320));
        b.setPadding(dp(24), dp(12), dp(24), dp(12));
        b.setStateListAnimator(null);
        int[][] states = {{android.R.attr.state_focused}, {}};
        b.setTextColor(new ColorStateList(states, new int[] {ON_ACCENT, TEXT}));
        StateListDrawable background = new StateListDrawable();
        background.addState(states[0], box(ACCENT));
        background.addState(states[1], box(SURFACE));
        b.setBackground(background);
        b.setOnClickListener(v -> action.run());
        add(parent, b, 16);
        return b;
    }

    private void add(LinearLayout parent, View view, int above) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        p.topMargin = dp(above);
        parent.addView(view, p);
    }

    private Drawable box(int color) {
        GradientDrawable d = new GradientDrawable();
        d.setColor(color);
        d.setCornerRadius(dp(6));
        return d;
    }

    private int dp(int n) {
        return Math.round(n * getResources().getDisplayMetrics().density);
    }

    private void keepOn(boolean on) {
        if (on) getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        else getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
    }

    // ---- the TV ----

    @Override
    public boolean dispatchKeyEvent(KeyEvent e) {
        if (video == 0 && pairing.code() == null && !isFinishing()) ui.removeCallbacks(leave); // somebody uses the app
        return super.dispatchKeyEvent(e);
    }

    @Override
    public void onBackPressed() {
        if (video != 0) closeVideo();
        else if (back != null) back.run();
        else finish();
    }

    @Override
    protected void onStop() {
        super.onStop();
        // Home, another app or sleep. Closed at once, so that the port is free and nothing plays unseen.
        if (video != 0) orders.ended(video);
        video = 0;
        web.loadUrl("about:blank");
        if (!isFinishing()) finish();
    }

    @Override
    protected void onDestroy() {
        ui.removeCallbacksAndMessages(null);
        if (contact != null) contact.interrupt();
        pairing.close();
        if (server != null) server.close();
        web.destroy();
        super.onDestroy();
    }
}
