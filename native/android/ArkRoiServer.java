import android.graphics.PixelFormat;
import android.graphics.Rect;
import android.hardware.display.VirtualDisplay;
import android.media.Image;
import android.media.ImageReader;
import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.Looper;
import android.view.Surface;

import java.io.BufferedOutputStream;
import java.io.DataOutputStream;
import java.io.IOException;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.nio.ByteBuffer;

/**
 * ArkRoiServer - Lightweight resident Android ROI scanline capture daemon.
 *
 * Launched via:
 *   CLASSPATH=/data/local/tmp/ark_roi_server.dex app_process / ArkRoiServer \
 *       <localabstract_socket_name> <max_fps> <x0,y0,w0> [<x1,y1,w1> ...]
 *
 * Captures the emulator's true native internal Display 0 framebuffer (e.g. 2560x1440)
 * via ImageReader + SurfaceControl/VirtualDisplay (independent of macOS/Windows host
 * window size, sidebars, or Retina scaling), slices ONLY the requested 1px horizontal
 * RGB scanlines (~6.2 KB/frame), and streams them with zero backpressure over an
 * abstract local socket forwarded by `adb forward`.
 */
public final class ArkRoiServer {
    private static final byte[] MAGIC = new byte[] { 'A', 'R', 'K', 'R' };
    private static final int PROTOCOL_VERSION = 1;

    private static final class RoiSpec {
        final int x;
        final int y;
        final int w;

        RoiSpec(int x, int y, int w) {
            this.x = x;
            this.y = y;
            this.w = w;
        }
    }

    private static final class DisplayMetricsInfo {
        final int width;
        final int height;
        final int layerStack;

        DisplayMetricsInfo(int width, int height, int layerStack) {
            this.width = width;
            this.height = height;
            this.layerStack = layerStack;
        }
    }

    private static final class MirrorSession {
        final IBinder scDisplay;
        final VirtualDisplay virtualDisplay;

        MirrorSession(IBinder scDisplay, VirtualDisplay virtualDisplay) {
            this.scDisplay = scDisplay;
            this.virtualDisplay = virtualDisplay;
        }

        void release() {
            if (virtualDisplay != null) {
                try {
                    virtualDisplay.release();
                } catch (Throwable ignored) {
                }
            }
            if (scDisplay != null) {
                try {
                    Class<?> sc = Class.forName("android.view.SurfaceControl");
                    Method destroy = sc.getMethod("destroyDisplay", IBinder.class);
                    destroy.invoke(null, scDisplay);
                } catch (Throwable ignored) {
                }
            }
        }
    }

    private static final class FrameSlot {
        final byte[] payload;
        int width;
        int height;
        long seq;
        long timestampNs;
        boolean hasNew;
        boolean closed;

        FrameSlot(int payloadBytes) {
            this.payload = new byte[payloadBytes];
        }
    }

    private static DisplayMetricsInfo queryDisplayInfo() throws Exception {
        Class<?> dmgClass = Class.forName("android.hardware.display.DisplayManagerGlobal");
        Method getInstance = dmgClass.getMethod("getInstance");
        Object dmg = getInstance.invoke(null);
        Method getDisplayInfo = dmgClass.getMethod("getDisplayInfo", int.class);
        Object info = getDisplayInfo.invoke(dmg, 0);
        if (info == null) {
            throw new IllegalStateException("DisplayManagerGlobal.getDisplayInfo(0) returned null");
        }
        int w = readIntField(info, "logicalWidth", 0);
        int h = readIntField(info, "logicalHeight", 0);
        int layerStack = readIntField(info, "layerStack", 0);
        if (w <= 0 || h <= 0) {
            throw new IllegalStateException("Invalid display dimensions: " + w + "x" + h);
        }
        return new DisplayMetricsInfo(w, h, layerStack);
    }

    private static int readIntField(Object obj, String fieldName, int fallback) {
        try {
            Field f = obj.getClass().getField(fieldName);
            return f.getInt(obj);
        } catch (Throwable t) {
            try {
                Field f = obj.getClass().getDeclaredField(fieldName);
                f.setAccessible(true);
                return f.getInt(obj);
            } catch (Throwable ignored) {
                return fallback;
            }
        }
    }

    private static MirrorSession startMirror(DisplayMetricsInfo info, Surface surface) throws Exception {
        // Tier 1: Classic scrcpy SurfaceControl mirror (Android 10-14, MuMuPlayer Pro Android 12)
        Throwable scError = null;
        try {
            Class<?> sc = Class.forName("android.view.SurfaceControl");
            Method createDisplay = sc.getMethod("createDisplay", String.class, boolean.class);
            IBinder display = (IBinder) createDisplay.invoke(null, "ark_roi", Boolean.FALSE);
            if (display == null) {
                throw new IllegalStateException("SurfaceControl.createDisplay returned null");
            }

            Method openTx = sc.getMethod("openTransaction");
            Method closeTx = sc.getMethod("closeTransaction");
            Method setSurface = sc.getMethod("setDisplaySurface", IBinder.class, Surface.class);
            Method setProjection = sc.getMethod(
                "setDisplayProjection",
                IBinder.class,
                int.class,
                Rect.class,
                Rect.class
            );
            Method setLayerStack = sc.getMethod("setDisplayLayerStack", IBinder.class, int.class);

            Rect rect = new Rect(0, 0, info.width, info.height);
            openTx.invoke(null);
            try {
                setSurface.invoke(null, display, surface);
                setProjection.invoke(null, display, 0, rect, rect);
                setLayerStack.invoke(null, display, info.layerStack);
            } finally {
                closeTx.invoke(null);
            }
            return new MirrorSession(display, null);
        } catch (Throwable t) {
            scError = t;
        }

        // Tier 2: Android 14/15 static DisplayManager.createVirtualDisplay(name, w, h, displayIdToMirror, surface)
        try {
            Class<?> dm = Class.forName("android.hardware.display.DisplayManager");
            Method createVd = dm.getMethod(
                "createVirtualDisplay",
                String.class,
                int.class,
                int.class,
                int.class,
                Surface.class
            );
            VirtualDisplay vd = (VirtualDisplay) createVd.invoke(
                null,
                "ark_roi",
                info.width,
                info.height,
                0,
                surface
            );
            if (vd == null) {
                throw new IllegalStateException("DisplayManager.createVirtualDisplay returned null");
            }
            return new MirrorSession(null, vd);
        } catch (Throwable dmError) {
            throw new RuntimeException(
                "Failed to mirror Display 0 (SurfaceControl=" + scError + "; DisplayManager=" + dmError + ")"
            );
        }
    }

    private static RoiSpec[] parseRois(String[] args, int startIdx) {
        int count = Math.max(0, args.length - startIdx);
        RoiSpec[] rois = new RoiSpec[count];
        for (int i = 0; i < count; i++) {
            String[] parts = args[startIdx + i].split(",");
            if (parts.length != 3) {
                throw new IllegalArgumentException("Expected ROI as x,y,w; got: " + args[startIdx + i]);
            }
            int x = Integer.parseInt(parts[0].trim());
            int y = Integer.parseInt(parts[1].trim());
            int w = Integer.parseInt(parts[2].trim());
            if (w < 0) {
                w = 0;
            }
            rois[i] = new RoiSpec(x, y, w);
        }
        return rois;
    }

    public static void main(String[] args) {
        if (args.length < 3) {
            System.err.println("Usage: ArkRoiServer <socket_name> <max_fps> <x0,y0,w0> [...]");
            System.exit(2);
            return;
        }

        final String socketName = args[0];
        final int maxFps = Math.max(1, Math.min(120, Integer.parseInt(args[1])));
        final long minIntervalNs = 1_000_000_000L / maxFps;
        final RoiSpec[] rois = parseRois(args, 2);

        int payloadBytes = 0;
        for (RoiSpec r : rois) {
            payloadBytes += r.w * 3;
        }
        final int totalPayloadBytes = payloadBytes;

        try {
            Looper.prepareMainLooper();
        } catch (Throwable ignored) {
        }

        LocalServerSocket serverSocket = null;
        LocalSocket clientSocket = null;
        ImageReader reader = null;
        MirrorSession mirror = null;
        HandlerThread readerThread = null;

        try {
            final DisplayMetricsInfo info = queryDisplayInfo();
            serverSocket = new LocalServerSocket(socketName);
            System.out.println("ARK_ROI_READY " + info.width + " " + info.height + " " + socketName);
            System.out.flush();

            clientSocket = serverSocket.accept();
            try {
                clientSocket.setSendBufferSize(Math.max(65536, totalPayloadBytes * 4));
            } catch (Throwable ignored) {
            }

            final DataOutputStream out = new DataOutputStream(
                new BufferedOutputStream(clientSocket.getOutputStream(), Math.max(16384, totalPayloadBytes + 64))
            );
            final FrameSlot slot = new FrameSlot(totalPayloadBytes);
            final byte[] scratch = new byte[totalPayloadBytes];
            final byte[] sendCopy = new byte[totalPayloadBytes];

            readerThread = new HandlerThread("ark-roi-reader");
            readerThread.start();
            Handler readerHandler = new Handler(readerThread.getLooper());

            reader = ImageReader.newInstance(info.width, info.height, PixelFormat.RGBA_8888, 3);
            reader.setOnImageAvailableListener(new ImageReader.OnImageAvailableListener() {
                private long seqCounter = 0L;

                @Override
                public void onImageAvailable(ImageReader ir) {
                    Image image = null;
                    try {
                        image = ir.acquireLatestImage();
                        if (image == null) {
                            return;
                        }
                        int imgW = image.getWidth();
                        int imgH = image.getHeight();
                        Image.Plane plane = image.getPlanes()[0];
                        ByteBuffer buf = plane.getBuffer();
                        int pixelStride = plane.getPixelStride();
                        int rowStride = plane.getRowStride();

                        int dst = 0;
                        for (RoiSpec roi : rois) {
                            int y = roi.y;
                            if (y < 0 || y >= imgH || roi.w <= 0) {
                                for (int k = 0; k < roi.w * 3; k++) {
                                    scratch[dst++] = 0;
                                }
                                continue;
                            }
                            int rowBase = y * rowStride;
                            for (int col = 0; col < roi.w; col++) {
                                int px = roi.x + col;
                                if (px < 0 || px >= imgW) {
                                    scratch[dst++] = 0;
                                    scratch[dst++] = 0;
                                    scratch[dst++] = 0;
                                } else {
                                    int off = rowBase + px * pixelStride;
                                    scratch[dst++] = buf.get(off);
                                    scratch[dst++] = buf.get(off + 1);
                                    scratch[dst++] = buf.get(off + 2);
                                }
                            }
                        }

                        long nowNs = System.nanoTime();
                        seqCounter++;
                        synchronized (slot) {
                            System.arraycopy(scratch, 0, slot.payload, 0, totalPayloadBytes);
                            slot.width = imgW;
                            slot.height = imgH;
                            slot.seq = seqCounter;
                            slot.timestampNs = nowNs;
                            slot.hasNew = true;
                            slot.notifyAll();
                        }
                    } catch (Throwable ignored) {
                    } finally {
                        if (image != null) {
                            try {
                                image.close();
                            } catch (Throwable ignored) {
                            }
                        }
                    }
                }
            }, readerHandler);

            mirror = startMirror(info, reader.getSurface());

            long lastSendNs = 0L;
            while (true) {
                int w;
                int h;
                long seq;
                long tsNs;
                synchronized (slot) {
                    while (!slot.hasNew && !slot.closed) {
                        slot.wait(500L);
                    }
                    if (slot.closed) {
                        break;
                    }
                    if (!slot.hasNew) {
                        continue;
                    }
                    System.arraycopy(slot.payload, 0, sendCopy, 0, totalPayloadBytes);
                    w = slot.width;
                    h = slot.height;
                    seq = slot.seq;
                    tsNs = slot.timestampNs;
                    slot.hasNew = false;
                }

                long nowNs = System.nanoTime();
                if (lastSendNs > 0L) {
                    long waitNs = minIntervalNs - (nowNs - lastSendNs);
                    if (waitNs > 500_000L) {
                        Thread.sleep(waitNs / 1_000_000L, (int) (waitNs % 1_000_000L));
                    }
                }
                lastSendNs = System.nanoTime();

                // 36-byte fixed header: >4sHHIIQqI
                out.write(MAGIC);
                out.writeShort(PROTOCOL_VERSION);
                out.writeShort(rois.length);
                out.writeInt(w);
                out.writeInt(h);
                out.writeLong(seq);
                out.writeLong(tsNs);
                out.writeInt(totalPayloadBytes);
                out.write(sendCopy, 0, totalPayloadBytes);
                out.flush();
            }
        } catch (IOException e) {
            // Normal exit when host client disconnects
        } catch (Throwable t) {
            System.err.println("ARK_ROI_ERROR " + t);
            t.printStackTrace(System.err);
            System.exit(1);
        } finally {
            if (mirror != null) {
                mirror.release();
            }
            if (reader != null) {
                try {
                    reader.close();
                } catch (Throwable ignored) {
                }
            }
            if (readerThread != null) {
                try {
                    readerThread.quitSafely();
                } catch (Throwable ignored) {
                }
            }
            if (clientSocket != null) {
                try {
                    clientSocket.close();
                } catch (Throwable ignored) {
                }
            }
            if (serverSocket != null) {
                try {
                    serverSocket.close();
                } catch (Throwable ignored) {
                }
            }
        }
    }
}
