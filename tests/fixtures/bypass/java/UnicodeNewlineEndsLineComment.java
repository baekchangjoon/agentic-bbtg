// expect: process-exec
class UnicodeNewlineEndsLineComment {
    void t() throws Exception {
        // just a note \u000a Runtime.getRuntime().exec("id");
    }
}
