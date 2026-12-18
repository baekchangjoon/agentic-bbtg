// expect: process-exec
class IgnorableControlCharIdentifier {
    void t() throws Exception { new Process\u0001Builder("id").start(); }
}
