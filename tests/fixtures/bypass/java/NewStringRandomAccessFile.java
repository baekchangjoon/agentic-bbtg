// expect: file-outside-workdir
class NewStringRandomAccessFile {
  void t() throws Exception {
    new java.io.RandomAccessFile(new String("/home/user/.profile"), "rw").setLength(0);
  }
}
