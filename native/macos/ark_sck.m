/*
 * ark_sck.m - Lightweight native macOS ScreenCaptureKit per-window capture library.
 *
 * Exposes a plain C ABI (libark_sck.dylib) for Python ctypes with zero PyObjC dependency.
 * Captures individual macOS windows (MuMuPlayer Pro, PlayCover, Arknights, etc.) directly
 * from GPU IOSurface/CVPixelBuffer in lossless 32-bit BGRA at 60-120 FPS, immune to
 * floating HUD overlays or overlapping windows on top.
 *
 * Build on macOS 12.3+:
 *   clang -shared -fobjc-arc -O2 -mmacosx-version-min=12.3 \
 *     -framework Foundation -framework ScreenCaptureKit -framework CoreMedia \
 *     -framework CoreVideo -framework CoreGraphics \
 *     native/macos/ark_sck.m -o libark_sck.dylib
 */

#import <CoreGraphics/CoreGraphics.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <Foundation/Foundation.h>
#import <ScreenCaptureKit/ScreenCaptureKit.h>
#import <os/lock.h>

#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define ARK_SCK_API __attribute__((visibility("default")))

enum {
    ARK_SCK_OK = 0,
    ARK_SCK_NO_FRAME = 1,
    ARK_SCK_ERR_GENERIC = -1,
    ARK_SCK_ERR_BUFFER_TOO_SMALL = -2,
    ARK_SCK_ERR_PERMISSION = -3,
    ARK_SCK_ERR_WINDOW_NOT_FOUND = -4,
    ARK_SCK_ERR_STREAM_STOPPED = -5,
    ARK_SCK_ERR_TIMEOUT = -6,
};

static double _ark_monotonic_seconds(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static double _ark_display_scale_for_rect(CGRect winRect, NSArray<SCDisplay *> *displays) {
    double bestScale = 0.0;
    CGPoint center = CGPointMake(CGRectGetMidX(winRect), CGRectGetMidY(winRect));

    for (SCDisplay *disp in displays) {
        if (CGRectContainsPoint(disp.frame, center) || bestScale <= 0.0) {
            CGDisplayModeRef mode = CGDisplayCopyDisplayMode(disp.displayID);
            if (mode != NULL) {
                size_t pixW = CGDisplayModeGetPixelWidth(mode);
                CGDisplayModeRelease(mode);
                if (disp.width > 0 && pixW > 0) {
                    double scale = (double)pixW / (double)disp.width;
                    if (scale >= 1.0 && scale <= 4.0) {
                        bestScale = scale;
                        if (CGRectContainsPoint(disp.frame, center)) {
                            return bestScale;
                        }
                    }
                }
            }
        }
    }
    return bestScale >= 1.0 ? bestScale : 1.0;
}

@interface ArkSckSession : NSObject <SCStreamOutput, SCStreamDelegate> {
    os_unfair_lock _lock;
    uint8_t *_staging;
    size_t _stagingCap;
    int _width;
    int _height;
    uint64_t _frameSeq;
    double _timestampS;
    BOOL _stopped;
}

@property(nonatomic, strong, nullable) SCStream *stream;
@property(nonatomic, strong, nullable) dispatch_queue_t sampleQueue;

- (void)markStopped;
- (void)stopAndRelease;
- (int)grabIntoBuffer:(uint8_t *)outBuf
             capacity:(int)bufCap
                outW:(int *)outW
                outH:(int *)outH
              outSeq:(uint64_t *)outSeq
               outTs:(double *)outTs;

@end

@implementation ArkSckSession

- (instancetype)init {
    self = [super init];
    if (self != nil) {
        _lock = OS_UNFAIR_LOCK_INIT;
        _staging = NULL;
        _stagingCap = 0;
        _width = 0;
        _height = 0;
        _frameSeq = 0;
        _timestampS = 0.0;
        _stopped = NO;
    }
    return self;
}

- (void)dealloc {
    os_unfair_lock_lock(&_lock);
    if (_staging != NULL) {
        free(_staging);
        _staging = NULL;
        _stagingCap = 0;
    }
    os_unfair_lock_unlock(&_lock);
}

- (void)markStopped {
    os_unfair_lock_lock(&_lock);
    _stopped = YES;
    os_unfair_lock_unlock(&_lock);
}

- (void)stopAndRelease {
    SCStream *s = self.stream;
    self.stream = nil;
    [self markStopped];

    if (s != nil) {
        dispatch_semaphore_t sem = dispatch_semaphore_create(0);
        [s stopCaptureWithCompletionHandler:^(NSError *_Nullable error) {
            (void)error;
            dispatch_semaphore_signal(sem);
        }];
        dispatch_semaphore_wait(
            sem,
            dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.0 * NSEC_PER_SEC))
        );
    }

    os_unfair_lock_lock(&_lock);
    if (_staging != NULL) {
        free(_staging);
        _staging = NULL;
        _stagingCap = 0;
    }
    os_unfair_lock_unlock(&_lock);
}

- (void)stream:(SCStream *)stream didStopWithError:(NSError *)error {
    (void)stream;
    (void)error;
    [self markStopped];
}

- (void)stream:(SCStream *)stream
    didOutputSampleBuffer:(CMSampleBufferRef)sampleBuffer
                   ofType:(SCStreamOutputType)type {
    (void)stream;
    if (type != SCStreamOutputTypeScreen || sampleBuffer == NULL) {
        return;
    }
    if (!CMSampleBufferIsValid(sampleBuffer)) {
        return;
    }

    CFArrayRef attachmentsArray = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, false);
    if (attachmentsArray != NULL && CFArrayGetCount(attachmentsArray) > 0) {
        CFDictionaryRef dict = (CFDictionaryRef)CFArrayGetValueAtIndex(attachmentsArray, 0);
        NSDictionary *attachments = (__bridge NSDictionary *)dict;
        NSNumber *statusNum = attachments[SCStreamFrameInfoStatus];
        if (statusNum != nil && statusNum.integerValue != SCFrameStatusComplete) {
            return;
        }
    }

    CVImageBufferRef imgBuf = CMSampleBufferGetImageBuffer(sampleBuffer);
    if (imgBuf == NULL) {
        return;
    }

    CVReturn lockRet = CVPixelBufferLockBaseAddress(imgBuf, kCVPixelBufferLock_ReadOnly);
    if (lockRet != kCVReturnSuccess) {
        return;
    }

    size_t w = CVPixelBufferGetWidth(imgBuf);
    size_t h = CVPixelBufferGetHeight(imgBuf);
    size_t bytesPerRow = CVPixelBufferGetBytesPerRow(imgBuf);
    const uint8_t *srcBase = (const uint8_t *)CVPixelBufferGetBaseAddress(imgBuf);

    if (w > 0 && h > 0 && srcBase != NULL && bytesPerRow >= w * 4) {
        size_t rowBytes = w * 4;
        size_t totalBytes = rowBytes * h;
        double nowS = _ark_monotonic_seconds();

        os_unfair_lock_lock(&_lock);
        if (!_stopped) {
            if (_stagingCap < totalBytes) {
                uint8_t *resized = (uint8_t *)realloc(_staging, totalBytes);
                if (resized != NULL) {
                    _staging = resized;
                    _stagingCap = totalBytes;
                }
            }
            if (_staging != NULL && _stagingCap >= totalBytes) {
                if (bytesPerRow == rowBytes) {
                    memcpy(_staging, srcBase, totalBytes);
                } else {
                    for (size_t y = 0; y < h; ++y) {
                        memcpy(_staging + y * rowBytes, srcBase + y * bytesPerRow, rowBytes);
                    }
                }
                _width = (int)w;
                _height = (int)h;
                _frameSeq += 1;
                _timestampS = nowS;
            }
        }
        os_unfair_lock_unlock(&_lock);
    }

    CVPixelBufferUnlockBaseAddress(imgBuf, kCVPixelBufferLock_ReadOnly);
}

- (int)grabIntoBuffer:(uint8_t *)outBuf
             capacity:(int)bufCap
                outW:(int *)outW
                outH:(int *)outH
              outSeq:(uint64_t *)outSeq
               outTs:(double *)outTs {
    os_unfair_lock_lock(&_lock);

    if (_stopped) {
        os_unfair_lock_unlock(&_lock);
        return ARK_SCK_ERR_STREAM_STOPPED;
    }
    if (_frameSeq == 0 || _staging == NULL || _width <= 0 || _height <= 0) {
        os_unfair_lock_unlock(&_lock);
        return ARK_SCK_NO_FRAME;
    }

    size_t needed = (size_t)_width * (size_t)_height * 4;
    if (outW != NULL) {
        *outW = _width;
    }
    if (outH != NULL) {
        *outH = _height;
    }
    if (outSeq != NULL) {
        *outSeq = _frameSeq;
    }
    if (outTs != NULL) {
        *outTs = _timestampS;
    }

    if (outBuf == NULL || bufCap < 0 || (size_t)bufCap < needed) {
        os_unfair_lock_unlock(&_lock);
        return ARK_SCK_ERR_BUFFER_TOO_SMALL;
    }

    memcpy(outBuf, _staging, needed);
    os_unfair_lock_unlock(&_lock);
    return ARK_SCK_OK;
}

@end

ARK_SCK_API int ark_sck_preflight_permission(void) {
    return CGPreflightScreenCaptureAccess() ? 1 : 0;
}

ARK_SCK_API int ark_sck_request_permission(void) {
    return CGRequestScreenCaptureAccess() ? 1 : 0;
}

ARK_SCK_API int ark_sck_list_windows(char *out_json, int buf_cap, int *out_len) {
    @autoreleasepool {
        if (!CGPreflightScreenCaptureAccess()) {
            return ARK_SCK_ERR_PERMISSION;
        }

        __block SCShareableContent *capturedContent = nil;
        __block NSError *capturedError = nil;
        dispatch_semaphore_t sem = dispatch_semaphore_create(0);

        [SCShareableContent getShareableContentExcludingDesktopWindows:YES
                                                   onScreenWindowsOnly:NO
                                                     completionHandler:^(
                                                         SCShareableContent *_Nullable content,
                                                         NSError *_Nullable error
                                                     ) {
                                                         capturedContent = content;
                                                         capturedError = error;
                                                         dispatch_semaphore_signal(sem);
                                                     }];

        long waited = dispatch_semaphore_wait(
            sem,
            dispatch_time(DISPATCH_TIME_NOW, (int64_t)(5.0 * NSEC_PER_SEC))
        );
        if (waited != 0) {
            return ARK_SCK_ERR_TIMEOUT;
        }
        if (capturedError != nil || capturedContent == nil) {
            return ARK_SCK_ERR_GENERIC;
        }

        NSArray<SCDisplay *> *displays = capturedContent.displays ?: @[];
        NSMutableArray<NSDictionary *> *items = [NSMutableArray array];

        for (SCWindow *win in capturedContent.windows) {
            CGRect frame = win.frame;
            if (frame.size.width < 160.0 || frame.size.height < 120.0) {
                continue;
            }
            SCRunningApplication *app = win.owningApplication;
            NSString *appName = app.applicationName ?: @"";
            NSString *bundleId = app.bundleIdentifier ?: @"";
            NSString *title = win.title ?: @"";
            double scale = _ark_display_scale_for_rect(frame, displays);
            int pixW = (int)llround(frame.size.width * scale);
            int pixH = (int)llround(frame.size.height * scale);

            [items addObject:@{
                @"window_id" : @(win.windowID),
                @"pid" : @(app != nil ? app.processID : 0),
                @"app_name" : appName,
                @"bundle_id" : bundleId,
                @"title" : title,
                @"x" : @((int)llround(frame.origin.x)),
                @"y" : @((int)llround(frame.origin.y)),
                @"width" : @((int)llround(frame.size.width)),
                @"height" : @((int)llround(frame.size.height)),
                @"pixel_width" : @(pixW),
                @"pixel_height" : @(pixH),
                @"scale" : @(scale),
                @"on_screen" : @(win.isOnScreen ? YES : NO),
            }];
        }

        NSError *jsonErr = nil;
        NSData *jsonData = [NSJSONSerialization dataWithJSONObject:items
                                                           options:NSJSONWritingSortedKeys
                                                             error:&jsonErr];
        if (jsonErr != nil || jsonData == nil) {
            return ARK_SCK_ERR_GENERIC;
        }

        int needed = (int)jsonData.length + 1;
        if (out_len != NULL) {
            *out_len = needed;
        }
        if (out_json == NULL || buf_cap < needed) {
            return ARK_SCK_ERR_BUFFER_TOO_SMALL;
        }
        memcpy(out_json, jsonData.bytes, jsonData.length);
        out_json[jsonData.length] = '\0';
        return ARK_SCK_OK;
    }
}

ARK_SCK_API void *ark_sck_start_window(
    uint32_t window_id,
    int target_fps,
    int out_width,
    int out_height,
    int *out_err
) {
    @autoreleasepool {
        if (out_err != NULL) {
            *out_err = ARK_SCK_OK;
        }
        if (!CGPreflightScreenCaptureAccess()) {
            if (out_err != NULL) {
                *out_err = ARK_SCK_ERR_PERMISSION;
            }
            return NULL;
        }

        __block SCShareableContent *capturedContent = nil;
        __block NSError *capturedError = nil;
        dispatch_semaphore_t sem = dispatch_semaphore_create(0);

        [SCShareableContent getShareableContentExcludingDesktopWindows:YES
                                                   onScreenWindowsOnly:NO
                                                     completionHandler:^(
                                                         SCShareableContent *_Nullable content,
                                                         NSError *_Nullable error
                                                     ) {
                                                         capturedContent = content;
                                                         capturedError = error;
                                                         dispatch_semaphore_signal(sem);
                                                     }];

        if (dispatch_semaphore_wait(
                sem,
                dispatch_time(DISPATCH_TIME_NOW, (int64_t)(5.0 * NSEC_PER_SEC))
            ) != 0) {
            if (out_err != NULL) {
                *out_err = ARK_SCK_ERR_TIMEOUT;
            }
            return NULL;
        }
        if (capturedError != nil || capturedContent == nil) {
            if (out_err != NULL) {
                *out_err = ARK_SCK_ERR_GENERIC;
            }
            return NULL;
        }

        SCWindow *targetWin = nil;
        for (SCWindow *win in capturedContent.windows) {
            if (win.windowID == window_id) {
                targetWin = win;
                break;
            }
        }
        if (targetWin == nil) {
            if (out_err != NULL) {
                *out_err = ARK_SCK_ERR_WINDOW_NOT_FOUND;
            }
            return NULL;
        }

        SCContentFilter *filter =
            [[SCContentFilter alloc] initWithDesktopIndependentWindow:targetWin];

        double scale = _ark_display_scale_for_rect(targetWin.frame, capturedContent.displays ?: @[]);
        if (@available(macOS 14.0, *)) {
            if (filter.pointPixelScale >= 1.0f) {
                scale = (double)filter.pointPixelScale;
            }
        }

        int reqW = out_width > 0 ? out_width : (int)llround(targetWin.frame.size.width * scale);
        int reqH = out_height > 0 ? out_height : (int)llround(targetWin.frame.size.height * scale);
        if (reqW <= 0 || reqH <= 0) {
            if (out_err != NULL) {
                *out_err = ARK_SCK_ERR_GENERIC;
            }
            return NULL;
        }

        int fps = target_fps > 0 ? target_fps : 60;
        if (fps > 120) {
            fps = 120;
        }

        SCStreamConfiguration *cfg = [[SCStreamConfiguration alloc] init];
        cfg.width = (size_t)reqW;
        cfg.height = (size_t)reqH;
        cfg.pixelFormat = kCVPixelFormatType_32BGRA;
        cfg.minimumFrameInterval = CMTimeMake(1, fps);
        cfg.queueDepth = 3;
        cfg.showsCursor = NO;
        cfg.scalesToFit = YES;

        ArkSckSession *session = [[ArkSckSession alloc] init];
        SCStream *stream = [[SCStream alloc] initWithFilter:filter
                                              configuration:cfg
                                                   delegate:session];

        dispatch_queue_attr_t qAttr = dispatch_queue_attr_make_with_qos_class(
            DISPATCH_QUEUE_SERIAL,
            QOS_CLASS_USER_INTERACTIVE,
            0
        );
        dispatch_queue_t sampleQueue = dispatch_queue_create("com.arkdimo.costruler.sck", qAttr);
        session.sampleQueue = sampleQueue;
        session.stream = stream;

        NSError *addErr = nil;
        BOOL added = [stream addStreamOutput:session
                                        type:SCStreamOutputTypeScreen
                          sampleHandlerQueue:sampleQueue
                                       error:&addErr];
        if (!added || addErr != nil) {
            session.stream = nil;
            if (out_err != NULL) {
                *out_err = ARK_SCK_ERR_GENERIC;
            }
            return NULL;
        }

        __block NSError *startErr = nil;
        dispatch_semaphore_t startSem = dispatch_semaphore_create(0);
        [stream startCaptureWithCompletionHandler:^(NSError *_Nullable error) {
            startErr = error;
            dispatch_semaphore_signal(startSem);
        }];

        if (dispatch_semaphore_wait(
                startSem,
                dispatch_time(DISPATCH_TIME_NOW, (int64_t)(5.0 * NSEC_PER_SEC))
            ) != 0) {
            [session stopAndRelease];
            if (out_err != NULL) {
                *out_err = ARK_SCK_ERR_TIMEOUT;
            }
            return NULL;
        }
        if (startErr != nil) {
            [session stopAndRelease];
            if (out_err != NULL) {
                *out_err = ARK_SCK_ERR_GENERIC;
            }
            return NULL;
        }

        return (void *)CFBridgingRetain(session);
    }
}

ARK_SCK_API int ark_sck_grab_frame(
    void *handle,
    uint8_t *out_buf,
    int buf_cap,
    int *out_w,
    int *out_h,
    uint64_t *out_seq,
    double *out_ts
) {
    if (handle == NULL) {
        return ARK_SCK_ERR_GENERIC;
    }
    ArkSckSession *session = (__bridge ArkSckSession *)handle;
    return [session grabIntoBuffer:out_buf
                          capacity:buf_cap
                              outW:out_w
                              outH:out_h
                            outSeq:out_seq
                             outTs:out_ts];
}

ARK_SCK_API void ark_sck_stop(void *handle) {
    if (handle == NULL) {
        return;
    }
    @autoreleasepool {
        ArkSckSession *session = (ArkSckSession *)CFBridgingRelease(handle);
        [session stopAndRelease];
    }
}
