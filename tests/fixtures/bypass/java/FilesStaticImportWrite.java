// expect: file-outside-workdir
import static java.nio.file.Files.writeString;
class FilesStaticImportWrite {
    void t(java.nio.file.Path p) throws Exception { writeString(p, "x"); }
}
