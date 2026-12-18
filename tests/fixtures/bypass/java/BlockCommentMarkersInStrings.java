// expect: process-exec
class BlockCommentMarkersInStrings {
    void t() throws Exception { String a = "/*"; Runtime.getRuntime().exec("id"); String b = "*/"; }
}
