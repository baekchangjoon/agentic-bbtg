// expect: file-outside-workdir
class NewStringAbsolutePrintWriter {
  void t() throws Exception {
    new java.io.PrintWriter(new String("/home/user/.bashrc")).println("x");
  }
}
