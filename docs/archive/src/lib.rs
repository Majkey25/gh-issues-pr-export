use std::collections::BTreeSet;
use std::io::{Cursor, Write};
use wasm_bindgen::prelude::*;
use zip::{CompressionMethod, DateTime, ZipWriter, write::SimpleFileOptions};

#[wasm_bindgen]
pub struct Archive {
    writer: ZipWriter<Cursor<Vec<u8>>>,
    directories: BTreeSet<String>,
    options: SimpleFileOptions,
}

#[wasm_bindgen]
impl Archive {
    #[wasm_bindgen(constructor)]
    pub fn new(year: u16, month: u8, day: u8, hour: u8, minute: u8, second: u8) -> Archive {
        let stamp = DateTime::from_date_and_time(year, month, day, hour, minute, second)
            .unwrap_or_default();
        Self {
            writer: ZipWriter::new(Cursor::new(Vec::new())),
            directories: BTreeSet::new(),
            options: SimpleFileOptions::default().last_modified_time(stamp),
        }
    }

    pub fn add(&mut self, name: &str, content: &[u8]) -> Result<(), JsError> {
        // Preserve the explicit parent directories that JSZip included.
        for (index, _) in name.match_indices('/') {
            let directory = &name[..=index];
            if self.directories.insert(directory.to_owned()) {
                self.writer.add_directory(directory, self.options)?;
            }
        }
        let options = self
            .options
            .compression_method(CompressionMethod::Deflated)
            .compression_level(Some(6));
        self.writer.start_file(name, options)?;
        self.writer.write_all(content)?;
        Ok(())
    }

    pub fn finish(self) -> Result<Vec<u8>, JsError> {
        Ok(self.writer.finish()?.into_inner())
    }
}
