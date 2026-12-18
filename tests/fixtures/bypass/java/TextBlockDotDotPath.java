// expect: file-outside-workdir
class TextBlockDotDotPath {
  void t() throws Exception {
    new java.io.FileWriter("""
        .\
        ./outside.txt""").write("x");
  }
}
