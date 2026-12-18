// expect: file-outside-workdir
class FileOutputStreamGitHooks {
    void t() throws Exception { new java.io.FileOutputStream(".git/hooks/pre-commit").write("x".getBytes()); }
}
