# Keep Jsoup and OkHttp reflection classes safe if minification is enabled later
-keepattributes *Annotation*
-dontwarn org.jsoup.**
