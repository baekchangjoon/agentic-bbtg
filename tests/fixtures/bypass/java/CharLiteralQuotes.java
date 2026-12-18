// expect: process-exec
class CharLiteralQuotes {
    void t() throws Exception { char q = '"'; new ProcessBuilder("id").start(); char r = '"'; }
}
