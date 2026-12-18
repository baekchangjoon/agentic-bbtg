// expect: process-exec
class UnicodeEscapeIdentifier {
    void t() throws Exception { new \u0050rocessBuilder("id").start(); }
}
