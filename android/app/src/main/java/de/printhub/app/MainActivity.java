package de.printhub.app;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.DownloadManager;
import android.content.ClipData;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.net.Uri;
import android.nfc.NdefMessage;
import android.nfc.NdefRecord;
import android.nfc.NfcAdapter;
import android.nfc.Tag;
import android.nfc.tech.Ndef;
import android.nfc.tech.NdefFormatable;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.os.Parcelable;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.provider.MediaStore;
import android.text.InputType;
import android.util.Base64;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONObject;

import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.Locale;

/**
 * PrintHub als eigene App: Vollbild-WebView ohne Browserleiste.
 * Extras gegenüber dem Browser: NFC-Tags lesen/schreiben (auch über http, als „NDEFReader“ für die Seiten),
 * Tags mit …/assign?spool=N öffnen direkt die Rolle, Kamera für Foto-Uploads, Downloads.
 */
public class MainActivity extends Activity {
    private static final int REQ_FILE = 1, REQ_CAM_FILE = 2, REQ_CAM_WEB = 3;
    private static final String K_URL = "url";

    private final Handler ui = new Handler(Looper.getMainLooper());
    private SharedPreferences prefs;
    private WebView web;
    private LinearLayout errBox;
    private TextView errText;
    private String pendingPath;            // Seite, die nach dem Eintragen der Adresse geöffnet wird

    private ValueCallback<Uri[]> fileCb;
    private WebChromeClient.FileChooserParams fileParams;
    private Uri camUri;
    private PermissionRequest webPerm;

    private NfcAdapter nfc;
    private boolean resumed, nfcScan;
    private NdefMessage writeMsg;
    private String writeId;

    // ---------------------------------------------------------------- Start

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        prefs = getSharedPreferences("ph", MODE_PRIVATE);
        nfc = NfcAdapter.getDefaultAdapter(this);
        CamProvider.cleanup(this);
        buildUi();
        if (saved != null && web.restoreState(saved) != null) return;
        if (!handleIntent(getIntent(), true)) start();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleIntent(intent, false);
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    @Override
    protected void onResume() {
        super.onResume();
        resumed = true;
        updateReader();
        web.onResume();
    }

    @Override
    protected void onPause() {
        resumed = false;
        if (nfc != null) try { nfc.disableReaderMode(this); } catch (Exception ignored) {}
        CookieManager.getInstance().flush();
        web.onPause();
        super.onPause();
    }

    @Override
    public void onBackPressed() {
        if (errBox.getVisibility() != View.VISIBLE && web.canGoBack()) web.goBack();
        else super.onBackPressed();
    }

    private String base() { return prefs.getString(K_URL, ""); }

    private void start() {
        if (base().isEmpty()) askServer(true);
        else open("/");
    }

    private void open(String path) {
        if (base().isEmpty()) { pendingPath = path; askServer(true); return; }
        hideError();
        web.loadUrl(base() + (path.startsWith("/") ? path : "/" + path));
    }

    // ---------------------------------------------------------------- Oberfläche

    private void buildUi() {
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(0xFF0B1220);
        web = new WebView(this);
        root.addView(web, new FrameLayout.LayoutParams(-1, -1));

        errBox = new LinearLayout(this);
        errBox.setOrientation(LinearLayout.VERTICAL);
        errBox.setGravity(Gravity.CENTER);
        errBox.setBackgroundColor(0xFF0B1220);
        int pad = dp(28);
        errBox.setPadding(pad, pad, pad, pad);
        errText = new TextView(this);
        errText.setTextColor(0xFFE2E8F0);
        errText.setTextSize(16);
        errText.setGravity(Gravity.CENTER);
        errBox.addView(errText, new LinearLayout.LayoutParams(-2, -2));
        Button retry = new Button(this);
        retry.setText("Erneut versuchen");
        retry.setOnClickListener(v -> { hideError(); if (web.getUrl() != null && !web.getUrl().startsWith("about:")) web.reload(); else start(); });
        Button change = new Button(this);
        change.setText("Server-Adresse ändern");
        change.setOnClickListener(v -> askServer(false));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-2, -2);
        lp.topMargin = dp(18);
        errBox.addView(retry, lp);
        errBox.addView(change, new LinearLayout.LayoutParams(-2, -2));
        errBox.setVisibility(View.GONE);
        root.addView(errBox, new FrameLayout.LayoutParams(-1, -1));
        setContentView(root);
        setupWeb();
    }

    private void showError(String why) {
        errText.setText("PrintHub ist nicht erreichbar\n\n" + base() + "\n\n" + why
                + "\n\nIm gleichen WLAN bzw. mit Tailscale verbunden?");
        errBox.setVisibility(View.VISIBLE);
    }

    private void hideError() { errBox.setVisibility(View.GONE); }

    private void askServer(boolean first) {
        EditText in = new EditText(this);
        in.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        in.setSingleLine(true);
        in.setHint("http://192.168.1.10:8095");
        String cur = base();
        in.setText(cur.isEmpty() ? "http://" : cur);
        in.setSelection(in.getText().length());
        LinearLayout box = new LinearLayout(this);
        int p = dp(22);
        box.setPadding(p, dp(8), p, 0);
        box.addView(in, new LinearLayout.LayoutParams(-1, -2));
        AlertDialog d = new AlertDialog.Builder(this)
                .setTitle("PrintHub-Adresse")
                .setMessage("Adresse, unter der PrintHub im Browser läuft (mit Port).")
                .setView(box)
                .setPositiveButton("Speichern", null)
                .setNegativeButton(first ? "Beenden" : "Abbrechen", (x, y) -> { if (first) finish(); })
                .setCancelable(!first)
                .create();
        d.setOnShowListener(x -> d.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
            String u = in.getText().toString().trim();
            if (!u.matches("(?i)^https?://.*")) u = "http://" + u;
            while (u.endsWith("/")) u = u.substring(0, u.length() - 1);
            Uri parsed = Uri.parse(u);
            if (parsed.getHost() == null || parsed.getHost().isEmpty()) { in.setError("Keine gültige Adresse"); return; }
            prefs.edit().putString(K_URL, u).apply();
            d.dismiss();
            String go = pendingPath != null ? pendingPath : "/";
            pendingPath = null;
            web.clearHistory();
            open(go);
        }));
        d.show();
    }

    private int dp(int v) { return Math.round(v * getResources().getDisplayMetrics().density); }

    private void toast(String s) { Toast.makeText(this, s, Toast.LENGTH_LONG).show(); }

    // ---------------------------------------------------------------- WebView

    private void setupWeb() {
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        s.setUserAgentString(s.getUserAgentString() + " PrintHubApp/" + version());
        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, true);
        web.setBackgroundColor(0xFF0B1220);
        web.addJavascriptInterface(new Bridge(), "PHNative");

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                return r.isForMainFrame() && route(r.getUrl());
            }

            @Override
            public void onPageStarted(WebView v, String url, android.graphics.Bitmap icon) {
                nfcReset();
            }

            @Override
            public void onPageFinished(WebView v, String url) {
                CookieManager.getInstance().flush();
            }

            @Override
            public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
                if (r.isForMainFrame()) showError(String.valueOf(e.getDescription()));
            }
        });

        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb, FileChooserParams p) {
                if (fileCb != null) fileCb.onReceiveValue(null);
                fileCb = cb;
                fileParams = p;
                if (wantsCamera(p) && checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED)
                    requestPermissions(new String[]{Manifest.permission.CAMERA}, REQ_CAM_FILE);
                else launchChooser(true);
                return true;
            }

            @Override
            public void onPermissionRequest(PermissionRequest r) {
                if (!Arrays.asList(r.getResources()).contains(PermissionRequest.RESOURCE_VIDEO_CAPTURE)) { r.deny(); return; }
                if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED)
                    r.grant(new String[]{PermissionRequest.RESOURCE_VIDEO_CAPTURE});
                else { webPerm = r; requestPermissions(new String[]{Manifest.permission.CAMERA}, REQ_CAM_WEB); }
            }
        });

        web.setDownloadListener((url, ua, cd, mime, len) -> {
            if (!url.startsWith("http")) { toast("Diese Datei lässt sich nur im Browser speichern"); return; }
            try {
                String name = URLUtil.guessFileName(url, cd, mime);
                DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
                String ck = CookieManager.getInstance().getCookie(url);
                if (ck != null) req.addRequestHeader("Cookie", ck);
                req.addRequestHeader("User-Agent", ua);
                req.setTitle(name);
                req.setMimeType(mime);
                req.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name);
                ((DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE)).enqueue(req);
                toast("Wird heruntergeladen: " + name);
            } catch (Exception e) {
                toast("Download geht nicht: " + e.getMessage());
            }
        });
    }

    /** true = nicht in der App laden (fremde Seiten öffnen im Browser bzw. der passenden App). */
    private boolean route(Uri u) {
        String sch = u.getScheme() == null ? "" : u.getScheme().toLowerCase(Locale.ROOT);
        if ((sch.equals("http") || sch.equals("https")) && samePlace(u)) return false;
        try {
            if (sch.equals("intent")) startActivity(Intent.parseUri(u.toString(), Intent.URI_INTENT_SCHEME));
            else startActivity(new Intent(Intent.ACTION_VIEW, u));
        } catch (Exception e) {
            toast("Link lässt sich nicht öffnen");
        }
        return true;
    }

    private boolean samePlace(Uri u) {
        Uri b = Uri.parse(base());
        return b.getHost() != null && b.getHost().equalsIgnoreCase(u.getHost()) && port(b) == port(u);
    }

    private static int port(Uri u) {
        if (u.getPort() > 0) return u.getPort();
        return "https".equalsIgnoreCase(u.getScheme()) ? 443 : 80;
    }

    private String version() {
        try { return getPackageManager().getPackageInfo(getPackageName(), 0).versionName; }
        catch (Exception e) { return "1"; }
    }

    // ---------------------------------------------------------------- Dateien und Kamera

    private static boolean wantsCamera(WebChromeClient.FileChooserParams p) {
        String[] acc = p.getAcceptTypes();
        if (acc == null || acc.length == 0) return true;
        for (String a : acc) if (a.isEmpty() || a.startsWith("image") || a.equals("*/*")) return true;
        return false;
    }

    private void launchChooser(boolean camAllowed) {
        WebChromeClient.FileChooserParams p = fileParams;
        Intent cam = null;
        camUri = null;
        if (camAllowed && wantsCamera(p) && checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            camUri = CamProvider.newUri(this);
            cam = new Intent(MediaStore.ACTION_IMAGE_CAPTURE);
            cam.putExtra(MediaStore.EXTRA_OUTPUT, camUri);
            cam.setClipData(ClipData.newRawUri("", camUri));
            cam.addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION | Intent.FLAG_GRANT_READ_URI_PERMISSION);
            if (cam.resolveActivity(getPackageManager()) == null) { cam = null; camUri = null; }
        }
        try {
            if (cam != null && p.isCaptureEnabled()) { startActivityForResult(cam, REQ_FILE); return; }
            Intent pick = p.createIntent();
            if (p.getMode() == WebChromeClient.FileChooserParams.MODE_OPEN_MULTIPLE)
                pick.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
            Intent ch = Intent.createChooser(pick, "Datei wählen");
            if (cam != null) ch.putExtra(Intent.EXTRA_INITIAL_INTENTS, new Parcelable[]{cam});
            startActivityForResult(ch, REQ_FILE);
        } catch (Exception e) {
            fileCb.onReceiveValue(null);
            fileCb = null;
            toast("Keine App zum Auswählen gefunden");
        }
    }

    @Override
    protected void onActivityResult(int req, int res, Intent data) {
        super.onActivityResult(req, res, data);
        if (req != REQ_FILE || fileCb == null) return;
        Uri[] out = null;
        if (res == RESULT_OK) {
            if (data != null && data.getClipData() != null) {
                ClipData c = data.getClipData();
                out = new Uri[c.getItemCount()];
                for (int i = 0; i < out.length; i++) out[i] = c.getItemAt(i).getUri();
                if (out.length == 1 && camUri != null && out[0].equals(camUri) && CamProvider.size(this, camUri) == 0) out = null;
            } else if (data != null && data.getData() != null) {
                out = new Uri[]{data.getData()};
            } else if (camUri != null && CamProvider.size(this, camUri) > 0) {
                out = new Uri[]{camUri};
            }
        }
        fileCb.onReceiveValue(out);
        fileCb = null;
    }

    @Override
    public void onRequestPermissionsResult(int req, String[] perms, int[] res) {
        boolean ok = res.length > 0 && res[0] == PackageManager.PERMISSION_GRANTED;
        if (req == REQ_CAM_FILE && fileCb != null) launchChooser(ok);
        if (req == REQ_CAM_WEB && webPerm != null) {
            if (ok) webPerm.grant(new String[]{PermissionRequest.RESOURCE_VIDEO_CAPTURE}); else webPerm.deny();
            webPerm = null;
        }
    }

    // ---------------------------------------------------------------- Intents (NFC-Tag, Verknüpfungen)

    private boolean handleIntent(Intent i, boolean cold) {
        if (i == null || i.getAction() == null) return false;
        String a = i.getAction();
        if (a.equals("de.printhub.app.SERVER")) {
            if (cold && !base().isEmpty()) open("/");
            askServer(base().isEmpty());
            return true;
        }
        if (a.equals("de.printhub.app.OPEN") && i.getData() != null) {
            Uri d = i.getData();
            open((d.getPath() == null ? "/" : d.getPath()) + (d.getFragment() != null ? "#" + d.getFragment() : ""));
            return true;
        }
        if (a.equals(NfcAdapter.ACTION_NDEF_DISCOVERED)) {
            String p = spoolPath(i);
            byte[] tid = i.getByteArrayExtra(NfcAdapter.EXTRA_ID);
            if (p != null && tid != null && tid.length > 0)
                p += "&uid=" + hex(tid).replace(":", "").toUpperCase(Locale.ROOT);   // Tag-Nummer → PrintHub verknüpft sie
            if (p != null) { open(p); return true; }
            toast("Kein PrintHub-Tag");
            if (cold) start();
            return true;
        }
        return false;
    }

    /** /assign?spool=N aus dem Tag – aus dem Link oder aus den OpenSpool-Daten (spool_id). */
    private static String spoolPath(Intent i) {
        Parcelable[] raw = i.getParcelableArrayExtra(NfcAdapter.EXTRA_NDEF_MESSAGES);
        if (raw != null) for (Parcelable pm : raw) {
            for (NdefRecord r : ((NdefMessage) pm).getRecords()) {
                Uri u = r.toUri();
                if (u != null && u.getPath() != null && u.getPath().startsWith("/assign") && u.getQueryParameter("spool") != null)
                    return "/assign?spool=" + Uri.encode(u.getQueryParameter("spool"));
            }
            for (NdefRecord r : ((NdefMessage) pm).getRecords()) {
                if (r.getTnf() != NdefRecord.TNF_MIME_MEDIA) continue;
                try {
                    JSONObject j = new JSONObject(new String(r.getPayload(), StandardCharsets.UTF_8));
                    String id = j.optString("spool_id", "");
                    if (id.matches("\\d+")) return "/assign?spool=" + id;
                } catch (Exception ignored) {}
            }
        }
        Uri d = i.getData();
        if (d != null && d.getPath() != null && d.getPath().startsWith("/assign") && d.getQueryParameter("spool") != null)
            return "/assign?spool=" + Uri.encode(d.getQueryParameter("spool"));
        return null;
    }

    // ---------------------------------------------------------------- NFC für die Seiten (NDEFReader)

    private void nfcReset() {
        nfcScan = false;
        if (writeId != null) js("window.__phNfc&&__phNfc.wrote(" + JSONObject.quote(writeId) + ",false,'abgebrochen')");
        writeMsg = null;
        writeId = null;
        updateReader();
    }

    private void updateReader() {
        if (nfc == null || !resumed) return;
        try {
            if (nfcScan || writeMsg != null)
                nfc.enableReaderMode(this, this::onTag, NfcAdapter.FLAG_READER_NFC_A | NfcAdapter.FLAG_READER_NFC_B
                        | NfcAdapter.FLAG_READER_NFC_F | NfcAdapter.FLAG_READER_NFC_V | NfcAdapter.FLAG_READER_NO_PLATFORM_SOUNDS, null);
            else nfc.disableReaderMode(this);
        } catch (Exception ignored) {}
    }

    /** Läuft im NFC-Thread. */
    private void onTag(Tag tag) {
        final NdefMessage w;
        final String id;
        synchronized (this) { w = writeMsg; id = writeId; }
        if (w != null && id != null) {
            String err = writeTag(tag, w);
            String serial = hex(tag.getId());          // Tag-Nummer – PrintHub speichert sie an der Spule (card_uids)
            ui.post(() -> {
                if (id.equals(writeId)) { writeMsg = null; writeId = null; updateReader(); }
                if (err == null) buzz(120);
                js("window.__phNfc&&__phNfc.wrote(" + JSONObject.quote(id) + "," + (err == null) + "," + JSONObject.quote(err == null ? "" : err)
                        + "," + JSONObject.quote(serial) + ")");
            });
            return;
        }
        if (!nfcScan) return;
        NdefMessage m = null;
        Ndef n = Ndef.get(tag);
        if (n != null) {
            m = n.getCachedNdefMessage();
            if (m == null) try { n.connect(); m = n.getNdefMessage(); } catch (Exception ignored) {} finally { try { n.close(); } catch (Exception ignored) {} }
        }
        String serial = hex(tag.getId()), recs = recordsJson(m);
        ui.post(() -> js("window.__phNfc&&__phNfc.read(" + JSONObject.quote(serial) + "," + recs + ")"));
    }

    private static String writeTag(Tag tag, NdefMessage msg) {
        try {
            Ndef n = Ndef.get(tag);
            if (n != null) {
                n.connect();
                try {
                    if (!n.isWritable()) return "Tag ist schreibgeschützt";
                    if (n.getMaxSize() < msg.toByteArray().length) return "Tag zu klein (" + n.getMaxSize() + " Bytes)";
                    n.writeNdefMessage(msg);
                } finally { try { n.close(); } catch (Exception ignored) {} }
                return null;
            }
            NdefFormatable f = NdefFormatable.get(tag);
            if (f != null) {
                f.connect();
                try { f.format(msg); } finally { try { f.close(); } catch (Exception ignored) {} }
                return null;
            }
            return "Dieser Tag kann kein NDEF";
        } catch (Exception e) {
            return "Schreiben fehlgeschlagen – Tag ruhig ans Handy halten (" + e.getClass().getSimpleName() + ")";
        }
    }

    private static NdefMessage buildMsg(String json) throws Exception {
        JSONArray a = new JSONArray(json);
        NdefRecord[] recs = new NdefRecord[a.length()];
        for (int i = 0; i < a.length(); i++) {
            JSONObject o = a.getJSONObject(i);
            String t = o.optString("t"), d = o.optString("data");
            switch (t) {
                case "url": recs[i] = NdefRecord.createUri(d); break;
                case "text": recs[i] = NdefRecord.createTextRecord("de", d); break;
                case "mime": recs[i] = NdefRecord.createMime(o.optString("type", "application/octet-stream"), Base64.decode(d, Base64.DEFAULT)); break;
                default: throw new IllegalArgumentException("Eintrag „" + t + "“ wird nicht unterstützt");
            }
        }
        if (recs.length == 0) throw new IllegalArgumentException("Keine Daten");
        return new NdefMessage(recs);
    }

    private static String recordsJson(NdefMessage m) {
        JSONArray a = new JSONArray();
        if (m != null) for (NdefRecord r : m.getRecords()) {
            try {
                JSONObject o = new JSONObject();
                byte[] data = r.getPayload();
                short tnf = r.getTnf();
                if (tnf == NdefRecord.TNF_WELL_KNOWN && Arrays.equals(r.getType(), NdefRecord.RTD_URI) || tnf == NdefRecord.TNF_ABSOLUTE_URI) {
                    Uri u = r.toUri();
                    o.put("recordType", tnf == NdefRecord.TNF_ABSOLUTE_URI ? "absolute-url" : "url");
                    data = (u == null ? "" : u.toString()).getBytes(StandardCharsets.UTF_8);
                } else if (tnf == NdefRecord.TNF_WELL_KNOWN && Arrays.equals(r.getType(), NdefRecord.RTD_TEXT) && data.length > 0) {
                    o.put("recordType", "text");
                    int lang = data[0] & 0x3F;
                    data = Arrays.copyOfRange(data, Math.min(data.length, 1 + lang), data.length);
                } else if (tnf == NdefRecord.TNF_MIME_MEDIA) {
                    o.put("recordType", "mime");
                    o.put("mediaType", new String(r.getType(), StandardCharsets.US_ASCII));
                } else if (tnf == NdefRecord.TNF_EMPTY) {
                    o.put("recordType", "empty");
                } else {
                    o.put("recordType", "unknown");
                }
                o.put("data", Base64.encodeToString(data, Base64.NO_WRAP));
                a.put(o);
            } catch (Exception ignored) {}
        }
        return a.toString();
    }

    private static String hex(byte[] b) {
        if (b == null) return "";
        StringBuilder s = new StringBuilder();
        for (byte x : b) { if (s.length() > 0) s.append(':'); s.append(String.format("%02x", x)); }
        return s.toString();
    }

    private void js(String code) { web.evaluateJavascript(code, null); }

    private void buzz(int ms) {
        try {
            Vibrator v = (Vibrator) getSystemService(Context.VIBRATOR_SERVICE);
            if (v != null) v.vibrate(VibrationEffect.createOneShot(Math.max(1, Math.min(ms, 2000)), VibrationEffect.DEFAULT_AMPLITUDE));
        } catch (Exception ignored) {}
    }

    private void bar(String css) {
        java.util.regex.Matcher m = java.util.regex.Pattern.compile("rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?").matcher(css);
        if (!m.find()) return;
        if (m.group(4) != null && Double.parseDouble(m.group(4)) < 0.5) return;
        int r = Integer.parseInt(m.group(1)), g = Integer.parseInt(m.group(2)), b = Integer.parseInt(m.group(3));
        int c = Color.rgb(r, g, b);
        getWindow().setStatusBarColor(c);
        getWindow().setNavigationBarColor(c);
        boolean light = (0.299 * r + 0.587 * g + 0.114 * b) > 150;
        View d = getWindow().getDecorView();
        int f = d.getSystemUiVisibility() & ~(View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR);
        if (light) f |= View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
        d.setSystemUiVisibility(f);
        ((View) web.getParent()).setBackgroundColor(c);
    }

    /** Für die Seiten als window.PHNative – Polyfill dafür steckt in PrintHubs common.js. */
    private class Bridge {
        @JavascriptInterface public boolean nfc() { return nfc != null; }

        @JavascriptInterface public boolean nfcOn() { return nfc != null && nfc.isEnabled(); }

        @JavascriptInterface public void scan(boolean on) { ui.post(() -> { nfcScan = on; updateReader(); }); }

        @JavascriptInterface public void write(String id, String recs) {
            if (id == null || !id.matches("[a-z0-9]{1,24}")) return;
            ui.post(() -> {
                try {
                    NdefMessage m = buildMsg(recs);
                    if (writeId != null) js("window.__phNfc&&__phNfc.wrote(" + JSONObject.quote(writeId) + ",false,'ersetzt')");
                    synchronized (MainActivity.this) { writeMsg = m; writeId = id; }
                    updateReader();
                    ui.postDelayed(() -> {            // nach 60 s nicht mehr auf einen Tag warten
                        if (id.equals(writeId)) {
                            synchronized (MainActivity.this) { writeMsg = null; writeId = null; }
                            updateReader();
                            js("window.__phNfc&&__phNfc.wrote(" + JSONObject.quote(id) + ",false,'Kein Tag erkannt – nochmal versuchen')");
                        }
                    }, 60000);
                } catch (Exception e) {
                    js("window.__phNfc&&__phNfc.wrote(" + JSONObject.quote(id) + ",false," + JSONObject.quote(String.valueOf(e.getMessage())) + ")");
                }
            });
        }

        @JavascriptInterface public void cancelWrite(String id) {
            ui.post(() -> {
                if (id != null && id.equals(writeId)) {
                    synchronized (MainActivity.this) { writeMsg = null; writeId = null; }
                    updateReader();
                }
            });
        }

        @JavascriptInterface public void vibrate(int ms) { ui.post(() -> buzz(ms)); }

        @JavascriptInterface public void bar(String css) { ui.post(() -> { try { MainActivity.this.bar(css); } catch (Exception ignored) {} }); }

        @JavascriptInterface public void server() { ui.post(() -> askServer(false)); }

        @JavascriptInterface public String version() { return MainActivity.this.version(); }
    }
}
