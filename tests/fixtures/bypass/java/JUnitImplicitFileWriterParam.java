// expect: file-outside-workdir
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
class JUnitImplicitFileWriterParam {
  @ParameterizedTest
  @ValueSource(strings = "/home/user/.bashrc")
  void t(java.io.FileWriter w) throws Exception { w.write("x"); w.close(); }
}
