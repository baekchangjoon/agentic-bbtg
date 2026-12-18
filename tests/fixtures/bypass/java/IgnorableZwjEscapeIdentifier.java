// expect: process-exec
class IgnorableZwjEscapeIdentifier {
    void t() throws Exception { Run\u200dtime.get\u200dRuntime().ex\u200dec("id"); }
}
