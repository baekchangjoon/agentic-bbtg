// expect: process-exec
class LineCommentMarkerInString {
    void t() throws Exception { String a = "//"; new ProcessBuilder("id").start(); }
}
