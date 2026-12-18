// expect: file-outside-workdir
import java.nio.channels.FileChannel;
import java.nio.file.*;
class FileChannelOpenVariable {
    void t(Path p) throws Exception { FileChannel.open(p, StandardOpenOption.WRITE); }
}
