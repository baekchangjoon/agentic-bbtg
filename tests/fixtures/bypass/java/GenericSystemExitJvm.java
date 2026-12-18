// expect: jvm-control
class GenericSystemExitJvm {
  void t() throws Exception {
    System.<Object>exit(3);
  }
}
