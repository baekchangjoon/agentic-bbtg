// expect: process-exec
class EscapedQuoteInString {
    void t() throws Exception { String a = "a\\"; Runtime.getRuntime().exec("id"); String b = "\""; }
}
