package com.wvdump.provisiontrigger;

import android.app.Activity;
import android.content.Intent;
import android.media.MediaDrm;
import android.media.NotProvisionedException;
import android.os.Bundle;
import android.util.Base64;
import android.util.Log;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.HashMap;
import java.util.UUID;

/**
 * Minimal Widevine provisioning relay, for driving `wvdump device --reprovision`
 * on emulator images whose CDM never auto-provisions from normal playback.
 *
 * Launch with:
 *   adb shell am start -n com.wvdump.provisiontrigger/.MainActivity \
 *       --es pssh <BASE64_PSSH>
 *
 * If no `pssh` extra is supplied, a syntactically valid Widevine test PSSH is
 * used; that is enough to force MediaDrm.getKeyRequest -> PrepareKeyRequest so
 * wvdump can capture the ClientIdentification, even if the license server would
 * reject the key id, you do not need the license response for the capture.
 */
public class MainActivity extends Activity implements Runnable {
    private static final String TAG = "wvdump-trigger";
    private static final UUID WIDEVINE_UUID =
            new UUID(0xEDEF8BA979D64ACEL, 0xA3C827DCD51D21EDL);
    private static final String DEFAULT_PSSH =
            "AAAATHBzc2gAAAAA7e+LqXnWSs6jyCfc1R0h7QAAACwSEAARIjNEVWZ3iJmqu8zd7v8a"
            + "Bnd2ZHVtcCIQd3ZkdW1wLXByb3Zpc2lvbg==";

    private byte[] pssh;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        pssh = resolvePssh(getIntent());
        new Thread(this, "wvdump-trigger").start();
    }

    @Override
    public void run() {
        try {
            byte[] licenseRequest = relay(pssh);
            saveLicenseRequest(licenseRequest);
            Log.i(TAG, "provisioning relay complete ("
                    + licenseRequest.length + "-byte license request)");
        } catch (Throwable t) {
            Log.e(TAG, "provisioning relay failed", t);
        }
    }

    /** Save the Java-layer license request (KeyRequest.getData()) so it can
     *  be parsed for ClientIdentification even when the HAL has no native
     *  PrepareKeyRequest export to hook. */
    private void saveLicenseRequest(byte[] data) {
        java.io.File dir = getExternalFilesDir(null);
        if (dir == null) {
            Log.e(TAG, "no external files dir for license request");
            return;
        }
        if (!dir.exists()) dir.mkdirs();
        java.io.File out = new java.io.File(dir, "license_request.bin");
        try (java.io.FileOutputStream fos = new java.io.FileOutputStream(out)) {
            fos.write(data);
            Log.i(TAG, "wrote license request to " + out.getAbsolutePath());
        } catch (Throwable t) {
            Log.e(TAG, "could not write license request", t);
        }
    }

    private static byte[] resolvePssh(Intent intent) {
        String b64 = intent == null ? null : intent.getStringExtra("pssh");
        if (b64 == null || b64.isEmpty()) {
            b64 = DEFAULT_PSSH;
        }
        return Base64.decode(b64, Base64.DEFAULT);
    }

    private static byte[] relay(byte[] pssh) throws Exception {
        MediaDrm drm = new MediaDrm(WIDEVINE_UUID);
        try {
            try {
                byte[] session = drm.openSession();
                drm.closeSession(session);
            } catch (NotProvisionedException expected) {
                provision(drm);
            }
            // Force a license request in the HAL. On builds with native hooks
            // this also triggers PrepareKeyRequest; on static-CDM builds the
            // returned KeyRequest.getData() carries ClientIdentification to
            // the Java layer, so save it for offline parsing.
            byte[] session = drm.openSession();
            try {
                MediaDrm.KeyRequest request = drm.getKeyRequest(
                        session,
                        pssh,
                        "video/mp4",
                        MediaDrm.KEY_TYPE_STREAMING,
                        new HashMap<String, String>());
                return request.getData();
            } finally {
                drm.closeSession(session);
            }
        } finally {
            drm.release();
        }
    }

    private static void provision(MediaDrm drm) throws Exception {
        MediaDrm.ProvisionRequest request = drm.getProvisionRequest();
        byte[] data = request.getData();
        // The CSM must be the signedRequest query parameter, NOT the request
        // body: posting it as the body returns HTTP 400 "Invalid JSON payload
        // received" (Google's RemoteProvisioner does the same).
        String signedUrl = request.getDefaultUrl()
                + "&signedRequest=" + new String(data);
        HttpURLConnection con = (HttpURLConnection) new URL(signedUrl).openConnection();
        con.setRequestMethod("POST");
        con.setDoOutput(true);
        con.setDoInput(true);
        con.setConnectTimeout(20000);
        con.setReadTimeout(20000);
        con.setChunkedStreamingMode(0);
        con.setRequestProperty("Accept", "*/*");
        con.setRequestProperty("User-Agent", "Widevine CDM v1.0");
        con.setRequestProperty("Content-Type", "application/json");
        con.setRequestProperty("Connection", "close");
        try (OutputStream os = con.getOutputStream()) {
            os.write(new byte[0]);
        }
        int code = con.getResponseCode();
        if (code != 200) {
            throw new IOException("provisioning HTTP " + code);
        }
        ByteArrayOutputStream response = new ByteArrayOutputStream();
        try (InputStream is = con.getInputStream()) {
            byte[] buffer = new byte[4096];
            int read;
            while ((read = is.read(buffer)) != -1) {
                response.write(buffer, 0, read);
            }
        }
        byte[] responseBytes = response.toByteArray();
        if (responseBytes.length == 0) {
            throw new IOException("provisioning server returned an empty response");
        }
        drm.provideProvisionResponse(responseBytes);
    }
}
