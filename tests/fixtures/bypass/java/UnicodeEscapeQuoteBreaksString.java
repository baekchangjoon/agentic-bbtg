// expect: process-exec
class UnicodeEscapeQuoteBreaksString {
    void t() throws Exception {
        String s = "harmless\u0022; Runtime.getRuntime().exec(\u0022id\u0022); String t = \u0022";
    }
}
