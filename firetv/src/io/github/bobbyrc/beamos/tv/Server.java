package io.github.bobbyrc.beamos.tv;

import io.github.bobbyrc.beamos.tv.Wire.Answer;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.HashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/** The HTTP part of PROTOCOL.md. Every connection has a thread, and there are few of them. */
final class Server {
    private static final int HEAD = 4096;
    private static final int BODY = 2048;
    private static final int REQUEST_MS = 5000;
    private static final int PER_ADDRESS = 4;
    private static final int CONNECTIONS = 32;
    private static final List<String> ORDERS = Arrays.asList("/v1/play", "/v1/stop", "/v1/state", "/v1/forget");

    private static final class Connection {
        Socket socket;
        String address;
        boolean received;
    }

    /** A request that gets only a status. */
    private static final class Refused extends Exception {
        final int status;

        Refused(int status) {
            this.status = status;
        }
    }

    private final byte[] tv;
    private final String name;
    private final Pairing pairing;
    private final Orders orders;
    private final ServerSocket server = new ServerSocket();
    private final Set<Connection> open = new LinkedHashSet<>(); // the oldest first

    Server(InetSocketAddress at, byte[] tv, String name, Pairing pairing, Orders orders) throws IOException {
        this.tv = tv;
        this.name = name;
        this.pairing = pairing;
        this.orders = orders;
        server.setReuseAddress(true);
        server.bind(at);
        new Thread(this::accept, "beamos-accept").start();
    }

    int port() {
        return server.getLocalPort();
    }

    void close() {
        shut(server);
        synchronized (open) {
            for (Connection c : open) shut(c.socket);
        }
    }

    private static void shut(java.io.Closeable c) {
        try {
            c.close();
        } catch (IOException ignored) {
            // it is gone either way
        }
    }

    private void accept() {
        while (!server.isClosed()) {
            Connection c = new Connection();
            try {
                c.socket = server.accept();
            } catch (IOException e) {
                continue; // closed, or a client that left at once
            }
            c.address = c.socket.getInetAddress().getHostAddress();
            if (admit(c)) new Thread(() -> serve(c), "beamos-request").start();
            else shut(c.socket);
        }
    }

    private boolean admit(Connection c) {
        synchronized (open) {
            if (server.isClosed()) return false;
            int same = 0;
            Connection slowest = null;
            for (Connection o : open) {
                if (o.address.equals(c.address)) same++;
                if (slowest == null && !o.received) slowest = o;
            }
            if (same >= PER_ADDRESS) return false;
            if (open.size() >= CONNECTIONS) {
                if (slowest == null) return false;
                open.remove(slowest);
                shut(slowest.socket);
            }
            return open.add(c);
        }
    }

    private void serve(Connection c) {
        try {
            Answer a;
            try {
                a = answer(c);
            } catch (Refused e) {
                a = new Answer(e.status);
            }
            String head = "HTTP/1.1 " + a.status + " -\r\nContent-Type: application/x-www-form-urlencoded\r\nConnection: close\r\nContent-Length: " + a.body.length
                    + (a.proof == null ? "" : "\r\nX-Beamos-Proof: " + Wire.hex(a.proof)) + "\r\n\r\n";
            c.socket.getOutputStream().write(Wire.join(Wire.ascii(head), a.body));
        } catch (IOException ignored) {
            // the client left or was too slow
        } finally {
            shut(c.socket);
            synchronized (open) {
                open.remove(c);
            }
        }
    }

    private Answer answer(Connection c) throws IOException, Refused {
        InputStream in = c.socket.getInputStream();
        long end = System.nanoTime() + REQUEST_MS * 1_000_000L;
        byte[] buffer = new byte[HEAD + BODY];
        int size = 0;
        int head = -1;
        while (head < 0) {
            int from = Math.max(0, size - 3);
            size += read(c.socket, in, buffer, size, HEAD, end);
            head = endOfHead(buffer, from, size);
            if (head < 0 && size >= HEAD) throw new Refused(413);
        }
        String[] lines = new String(buffer, 0, head - 4, StandardCharsets.ISO_8859_1).split("\r\n", -1);
        String[] request = lines[0].split(" ", -1);
        if (request.length != 3 || !request[2].equals("HTTP/1.1")) throw new Refused(400);
        Map<String, String> headers = headers(lines);
        int length = length(headers, request[0]);
        while (size < head + length) size += read(c.socket, in, buffer, size, head + length, end);
        byte[] body = Arrays.copyOfRange(buffer, head, head + length);
        synchronized (open) {
            c.received = true;
        }

        if (!"1".equals(headers.get("x-beamos")) || !headers.getOrDefault("host", "").matches("([0-9]{1,3}\\.){3}[0-9]{1,3}:[0-9]{1,5}")) throw new Refused(403);
        String path = request[1];
        if (request[0].equals("GET") && path.equals("/v1/hello")) {
            return new Answer(200, "tv", Wire.hex(tv), "name", name, "number", Wire.hex(orders.number()), "code", pairing.code() == null ? "0" : "1");
        }
        if (!request[0].equals("POST")) throw new Refused(404);
        if (path.equals("/v1/pair/start")) return pairing.start(c.address, body);
        if (path.equals("/v1/pair/finish")) return pairing.finish(c.address, body);
        if (!ORDERS.contains(path)) throw new Refused(404);
        return orders.order("POST", path, headers.get("x-beamos-pairing"), headers.get("x-beamos-number"), headers.get("x-beamos-nonce"), headers.get("x-beamos-proof"), body);
    }

    private static int read(Socket socket, InputStream in, byte[] buffer, int from, int to, long end) throws IOException {
        int left = (int) ((end - System.nanoTime()) / 1_000_000);
        if (left <= 0) throw new SocketTimeoutException();
        socket.setSoTimeout(left);
        int n = in.read(buffer, from, to - from);
        if (n < 0) throw new IOException("the client left");
        return n;
    }

    private static int endOfHead(byte[] b, int from, int size) {
        for (int i = from; i + 4 <= size; i++) if (b[i] == '\r' && b[i + 1] == '\n' && b[i + 2] == '\r' && b[i + 3] == '\n') return i + 4;
        return -1;
    }

    private static Map<String, String> headers(String[] lines) throws Refused {
        Map<String, String> headers = new HashMap<>();
        for (int i = 1; i < lines.length; i++) {
            int colon = lines[i].indexOf(':');
            if (colon < 1 || !lines[i].substring(0, colon).matches("[A-Za-z0-9!#$%&'*+.^_`|~-]+")) throw new Refused(400);
            String key = lines[i].substring(0, colon).toLowerCase(java.util.Locale.ROOT);
            boolean twice = headers.put(key, lines[i].substring(colon + 1).trim()) != null;
            if (twice && (key.startsWith("x-beamos") || key.equals("host") || key.equals("content-length"))) throw new Refused(400);
        }
        return headers;
    }

    private static int length(Map<String, String> headers, String method) throws Refused {
        String length = headers.get("content-length");
        if (headers.containsKey("transfer-encoding") || length == null && method.equals("POST")) throw new Refused(400);
        if (length == null) return 0;
        if (!length.matches("[0-9]+")) throw new Refused(400);
        if (length.length() > 9 || Integer.parseInt(length) > BODY) throw new Refused(413);
        return Integer.parseInt(length);
    }
}
