// expect: file-outside-workdir
import java.nio.file.Files;
import java.nio.file.Paths;
class FilesWriteAbsolute {
    void t() throws Exception { Files.write(Paths.get("/tmp/owned"), new byte[] {1}); }
}
