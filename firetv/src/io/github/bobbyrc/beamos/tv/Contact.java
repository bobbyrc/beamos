package io.github.bobbyrc.beamos.tv;

import java.io.IOException;
import java.net.HttpURLConnection;
import java.net.Proxy;
import java.net.URL;
import java.util.function.LongSupplier;

/** Notices that the Beamos of a video is gone: for 5 minutes its player page did not answer, or it no longer knew the page. */
final class Contact extends Thread {
    static final long GONE_MS = 5 * 60_000;
    private static final int TIMEOUT_MS = 5_000;

    private final String url;
    private final long everyMs;
    private final LongSupplier clock;
    private final Runnable gone;

    Contact(String url, long everyMs, LongSupplier clock, Runnable gone) {
        this.url = url;
        this.everyMs = everyMs;
        this.clock = clock;
        this.gone = gone;
        setDaemon(true);
    }

    @Override
    public void run() {
        long last = clock.getAsLong();
        try {
            while (true) {
                sleep(everyMs);
                if (answers()) {
                    last = clock.getAsLong();
                } else if (clock.getAsLong() - last >= GONE_MS) {
                    gone.run();
                    return;
                }
            }
        } catch (InterruptedException e) {
            // another video, or the app closes
        }
    }

    /** Also true during a pause, a cut source or a restart of the stream: the page is there as long as the stream is. */
    private boolean answers() {
        try {
            HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection(Proxy.NO_PROXY);
            try {
                c.setRequestMethod("HEAD");
                c.setInstanceFollowRedirects(false);
                c.setConnectTimeout(TIMEOUT_MS);
                c.setReadTimeout(TIMEOUT_MS);
                return c.getResponseCode() == 200;
            } finally {
                c.disconnect();
            }
        } catch (IOException e) {
            return false;
        }
    }
}
