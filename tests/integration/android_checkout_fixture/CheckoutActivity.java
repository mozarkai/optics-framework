package org.optics.checkout;

import android.app.Activity;
import android.os.Bundle;
import android.webkit.WebView;
import android.widget.Button;

public final class CheckoutActivity extends Activity {
    @Override
    public void onCreate(Bundle state) {
        super.onCreate(state);
        Button checkout = new Button(this);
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
