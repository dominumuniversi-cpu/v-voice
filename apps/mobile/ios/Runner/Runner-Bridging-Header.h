//
//  Runner-Bridging-Header.h
//  Пустой намеренно: GeneratedPluginRegistrant регистрируется из Swift (AppDelegate.swift),
//  а Objective-C-объявлений, нужных Swift, у нас нет.
//
//  Почему не #import "GeneratedPluginRegistrant.h": он тянет <Flutter/Flutter.h>, а Xcode
//  собирает из bridging header предкомпилированный заголовок (PCH) ДО применения модульных
//  карт CocoaPods. Результат — "failed to emit precompiled header … 'Flutter/Flutter.h' file
//  not found" на каждом прогоне CI (проверено на macOS 15 + Xcode 16.4, 01.12.2026).
//
