// Private macOS test runner. Linux and its nested Firecracker guest live
// entirely in memory. The second serial port belongs to the test process.
#import <Foundation/Foundation.h>
#import <Virtualization/Virtualization.h>

@interface Observer : NSObject<VZVirtualMachineDelegate>
@end

@implementation Observer
- (void)guestDidStopVirtualMachine:(VZVirtualMachine *)machine {
    exit(0);
}

- (void)virtualMachine:(VZVirtualMachine *)machine didStopWithError:(NSError *)error {
    fprintf(stderr, "Guest stopped unexpectedly (%ld)\n", (long)error.code);
    exit(2);
}
@end

static VZVirtualMachine *vm;
static Observer *observer;

static VZSerialPortConfiguration *port(NSFileHandle *input, NSFileHandle *output) {
    VZSerialPortConfiguration *serial = [[VZVirtioConsoleDeviceSerialPortConfiguration alloc] init];
    serial.attachment = [[VZFileHandleSerialPortAttachment alloc]
        initWithFileHandleForReading:input fileHandleForWriting:output];
    return serial;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        BOOL forward = argc == 4 && strcmp(argv[3], "--forward") == 0;
        BOOL lifecycle = argc == 4 && strcmp(argv[3], "--lifecycle") == 0;
        if ((argc != 3 && !forward && !lifecycle) || ![VZGenericPlatformConfiguration isNestedVirtualizationSupported]) {
            fprintf(stderr, "Expected a nested virtualization host, Linux kernel and lab image\n");
            return 4;
        }
        VZVirtualMachineConfiguration *cfg = [[VZVirtualMachineConfiguration alloc] init];
        VZGenericPlatformConfiguration *platform = [[VZGenericPlatformConfiguration alloc] init];
        platform.nestedVirtualizationEnabled = YES;
        cfg.platform = platform;
        cfg.CPUCount = 3;
        // Admission needs 4 GiB of headroom in addition to the VM and scratch.
        cfg.memorySize = (lifecycle ? 8ULL : 3ULL) * 1024 * 1024 * 1024;
        cfg.entropyDevices = @[[[VZVirtioEntropyDeviceConfiguration alloc] init]];
        NSURL *kernel = [NSURL fileURLWithPath:[NSString stringWithUTF8String:argv[1]]];
        VZLinuxBootLoader *loader = [[VZLinuxBootLoader alloc] initWithKernelURL:kernel];
        loader.initialRamdiskURL = [NSURL fileURLWithPath:[NSString stringWithUTF8String:argv[2]]];
        loader.commandLine = [NSString stringWithFormat:
            @"console=hvc0 rdinit=/init loglevel=4 panic=-1 cells.fixture=1 fixture_clock=%lld%@",
            (long long)time(NULL), forward ? @" cells.forward=1" : lifecycle ? @" cells.lifecycle=1" : @""];
        cfg.bootLoader = loader;
        cfg.serialPorts = @[port(nil, NSFileHandle.fileHandleWithStandardError),
                            port(NSFileHandle.fileHandleWithStandardInput,
                                 NSFileHandle.fileHandleWithStandardOutput)];
        cfg.networkDevices = @[];
        cfg.storageDevices = @[];
        cfg.directorySharingDevices = @[];
        cfg.socketDevices = @[];
        NSError *error = nil;
        if (![cfg validateWithError:&error]) {
            fprintf(stderr, "Invalid VM configuration (%ld)\n", (long)error.code);
            return 5;
        }
        vm = [[VZVirtualMachine alloc] initWithConfiguration:cfg];
        observer = [Observer new];
        vm.delegate = observer;
        [vm startWithCompletionHandler:^(NSError *error) {
            if (error) {
                fprintf(stderr, "VM failed to start (%ld)\n", (long)error.code);
                exit(6);
            }
        }];
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 240LL * NSEC_PER_SEC),
                       dispatch_get_main_queue(), ^{ exit(124); });
        dispatch_main();
    }
}
