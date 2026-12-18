// expect: file-outside-workdir
class SpringFileSystemResource {
  void t() throws Exception {
    new org.springframework.core.io.FileSystemResource("/home/user/.bashrc").getOutputStream().write(1);
  }
}
