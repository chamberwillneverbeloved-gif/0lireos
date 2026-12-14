package com.local.clipper;

import android.app.Activity;
import android.content.ContentValues;
import android.content.Intent;
import android.net.Uri;
import android.os.*;
import android.provider.MediaStore;
import android.webkit.*;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;
import com.yausername.ffmpeg.FFmpeg;
import com.yausername.youtubedl_android.YoutubeDL;
import java.io.*;
import java.nio.file.*;

public class MainActivity extends Activity {
  private WebView web;
  private ValueCallback<Uri[]> picker;
  private final Handler ui = new Handler(Looper.getMainLooper());
  private static boolean started;

  @Override protected void onCreate(Bundle state) {
    super.onCreate(state);
    getWindow().addFlags(android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
    web = new WebView(this);
    web.setFitsSystemWindows(true);
    web.getSettings().setJavaScriptEnabled(true);
    web.getSettings().setDomStorageEnabled(true);
    web.setWebViewClient(new WebViewClient() {
      @Override public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
        if (r.isForMainFrame()) ui.postDelayed(() -> v.loadUrl("http://127.0.0.1:8765"), 1500);
      }
    });
    web.setWebChromeClient(new WebChromeClient() {
      @Override public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb, FileChooserParams p) {
        picker = cb;
        startActivityForResult(p.createIntent(), 1);
        return true;
      }
    });
    setContentView(web);
    if (!started) {
      started = true;
      new Thread(this::startServer).start();
    }
    web.loadUrl("http://127.0.0.1:8765");
  }

  private void startServer() {
    try {
      YoutubeDL.getInstance().init(getApplication());
      FFmpeg.getInstance().init(getApplication());
      File dir = new File(getFilesDir(), "clipper");
      dir.mkdirs();
      for (String name : getAssets().list("clipper"))
        try (InputStream in = getAssets().open("clipper/" + name)) {
          Files.copy(in, new File(dir, name).toPath(), StandardCopyOption.REPLACE_EXISTING);
        }
      new Thread(() -> saveClips(dir)).start();
      if (!Python.isStarted()) Python.start(new AndroidPlatform(getApplication()));
      String libs = new File(getNoBackupFilesDir(), "youtubedl-android/packages").getAbsolutePath();
      Python.getInstance().getModule("android_main").callAttr("start",
          dir.getAbsolutePath(), getApplicationInfo().nativeLibraryDir,
          libs + "/ffmpeg/usr/lib:" + libs + "/python/usr/lib");
    } catch (Exception e) {
      ui.post(() -> android.widget.Toast.makeText(this, "Start failed: " + e, 1).show());
    }
  }

  /** Copies finished MP4s to Movies/ClipperStudio so the gallery can see them. */
  private void saveClips(File dir) {
    android.content.SharedPreferences done = getSharedPreferences("saved", MODE_PRIVATE);
    while (true) {
      for (String sub : new String[]{"jobs", "exports"}) scan(new File(dir, sub), done);
      SystemClock.sleep(10000);
    }
  }

  private void scan(File f, android.content.SharedPreferences done) {
    if (f.isDirectory()) {
      File[] kids = f.listFiles();
      if (kids != null && !f.getName().startsWith(".")) for (File k : kids) scan(k, done);
      return;
    }
    String key = f.getAbsolutePath() + f.length();
    if (!f.getName().endsWith(".mp4") || done.contains(key)
        || System.currentTimeMillis() - f.lastModified() < 30000) return;
    ContentValues v = new ContentValues();
    v.put(MediaStore.MediaColumns.DISPLAY_NAME, f.getName());
    v.put(MediaStore.MediaColumns.MIME_TYPE, "video/mp4");
    v.put(MediaStore.MediaColumns.RELATIVE_PATH, "Movies/ClipperStudio");
    try {
      Uri uri = getContentResolver().insert(MediaStore.Video.Media.EXTERNAL_CONTENT_URI, v);
      try (OutputStream out = getContentResolver().openOutputStream(uri)) {
        Files.copy(f.toPath(), out);
      }
      done.edit().putBoolean(key, true).apply();
    } catch (Exception e) {
      android.util.Log.w("Clipper", e);
    }
  }

  @Override protected void onActivityResult(int req, int res, Intent data) {
    if (req == 1 && picker != null) {
      picker.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(res, data));
      picker = null;
    }
  }

  @Override public void onBackPressed() {
    moveTaskToBack(true);
  }
}
