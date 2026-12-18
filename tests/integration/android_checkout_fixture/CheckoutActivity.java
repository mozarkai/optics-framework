package org.optics.checkout;

import android.app.Activity;
import android.media.MediaPlayer;
import android.net.Uri;
import android.os.Bundle;
import java.io.File;
import android.webkit.WebView;
import android.widget.Button;

public final class CheckoutActivity extends Activity {
    private MediaPlayer player;

    @Override
    protected void onDestroy() {
        if (player != null) player.release();
        super.onDestroy();
    }

    @Override
    public void onCreate(Bundle state) {
        super.onCreate(state);
        Button checkout = new Button(this);
        File receipt = new File(getExternalFilesDir(null), "receipt.wav");
        if (receipt.isFile()) {
            checkout.setText("Play receipt");
            checkout.setOnClickListener(button -> {
                if (player == null) player = MediaPlayer.create(this, Uri.fromFile(receipt));
                player.start();
            });
            setContentView(checkout);
            return;
        }
        checkout.setText("Open checkout");
        checkout.setOnClickListener(button -> {
            WebView.setWebContentsDebuggingEnabled(true);
            WebView page = new WebView(this);
            page.getSettings().setJavaScriptEnabled(true);
            setContentView(page);
            String url = getIntent().getStringExtra("checkoutUrl");
            page.loadUrl(url == null ? "http://127.0.0.1:8762/" : url);
        });
        setContentView(checkout);
    }
}
