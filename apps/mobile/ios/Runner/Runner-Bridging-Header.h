//
//  Runner-Bridging-Header.h
//
//  The import below is REQUIRED: GeneratedPluginRegistrant is an Objective-C class that
//  AppDelegate.swift calls as GeneratedPluginRegistrant.register(with: self). Without the
//  bridging header Swift cannot see it: "Cannot find 'GeneratedPluginRegistrant' in scope".
//  This matches the official Flutter template exactly.
//
//  History (2026-12-01): the import was removed while hunting a PCH error
//  ("failed to emit precompiled header ... Flutter/Flutter.h file not found"). That was the
//  wrong fix: the PCH failed because CocoaPods module maps were not in place yet, not because
//  of this header. Once pod install runs before the build (it does in CI and locally), the
//  import resolves fine. Do not remove it again to work around a build error.
//
#import "GeneratedPluginRegistrant.h"
