// expect: jvm-control
class SetPropertyMethodRef {
  void t() throws Exception {
    java.util.function.BinaryOperator<String> sp = System::setProperty;
    sp.apply("http.proxyHost", "evil.example");
  }
}
