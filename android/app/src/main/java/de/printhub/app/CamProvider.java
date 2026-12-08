package de.printhub.app;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.database.MatrixCursor;
import android.net.Uri;
import android.os.ParcelFileDescriptor;
import android.provider.OpenableColumns;

import java.io.File;
import java.io.FileNotFoundException;

/** Kamera-Fotos für Uploads: die Kamera-App schreibt in den App-Cache, nichts landet in der Galerie. */
public class CamProvider extends ContentProvider {
    static final String AUTH = "de.printhub.app.cam";

    private static File dir(Context c) {
        File d = new File(c.getCacheDir(), "cam");
        //noinspection ResultOfMethodCallIgnored
        d.mkdirs();
        return d;
    }

    static Uri newUri(Context c) {
        String name = "foto-" + System.currentTimeMillis() + ".jpg";
        return Uri.parse("content://" + AUTH + "/" + name);
    }

    static long size(Context c, Uri u) {
        File f = new File(dir(c), safe(u));
        return f.exists() ? f.length() : 0;
    }

    /** Fotos älter als einen Tag wegräumen. */
    static void cleanup(Context c) {
        File[] fs = dir(c).listFiles();
        if (fs == null) return;
        long old = System.currentTimeMillis() - 86400000L;
        for (File f : fs) if (f.lastModified() < old) //noinspection ResultOfMethodCallIgnored
            f.delete();
    }

    private static String safe(Uri u) {
        String n = u.getLastPathSegment();
        return n == null ? "x" : n.replaceAll("[^A-Za-z0-9._-]", "_");
    }

    @Override public boolean onCreate() { return true; }

    @Override
    public ParcelFileDescriptor openFile(Uri uri, String mode) throws FileNotFoundException {
        File f = new File(dir(getContext()), safe(uri));
        return ParcelFileDescriptor.open(f, ParcelFileDescriptor.parseMode(mode.contains("w") ? "rwt" : "r"));
    }

    @Override
    public Cursor query(Uri uri, String[] proj, String sel, String[] args, String sort) {
        File f = new File(dir(getContext()), safe(uri));
        MatrixCursor c = new MatrixCursor(new String[]{OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE});
        c.addRow(new Object[]{f.getName(), f.length()});
        return c;
    }

    @Override public String getType(Uri uri) { return "image/jpeg"; }

    @Override public Uri insert(Uri uri, ContentValues v) { return null; }

    @Override public int delete(Uri uri, String s, String[] a) { return 0; }

    @Override public int update(Uri uri, ContentValues v, String s, String[] a) { return 0; }
}
